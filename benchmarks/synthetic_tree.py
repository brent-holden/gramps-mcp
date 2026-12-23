# mypy: disable-error-code="import-untyped"

"""Deterministic synthetic Gramps trees for scale benchmarks.

The generator writes one JSONL file per object type plus a ``manifest.json``
that records the generator version, seed, resolved spec, object counts, and
SHA-256 hashes of every emitted file.  Generation uses only
``random.Random(seed)`` and fixed lookup tables, so the same spec always
produces byte-identical output.

No large generated artifacts are committed: callers choose an output
directory (usually a temporary directory) and the manifest makes a run
reproducible and verifiable.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import tempfile
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator, Sequence
from urllib.parse import unquote

GENERATOR_NAME = "gramps-mcp-synthetic-tree"
GENERATOR_VERSION = "1.0.0"
DEFAULT_SEED = 20261223

OBJECT_TYPES = (
    "person",
    "family",
    "event",
    "place",
    "source",
    "citation",
    "note",
    "media",
    "repository",
    "tag",
)

COLLECTION_TYPES = {
    "people": "person",
    "families": "family",
    "events": "event",
    "places": "place",
    "sources": "source",
    "citations": "citation",
    "notes": "note",
    "media": "media",
    "repositories": "repository",
    "tags": "tag",
}

PROFILE_DEFAULTS: dict[str, dict[str, int]] = {
    "ci": {"people": 1_000, "embedding_count": 512, "embedding_dimensions": 64},
    "medium": {
        "people": 10_000,
        "embedding_count": 20_000,
        "embedding_dimensions": 768,
    },
    "large": {
        "people": 100_000,
        "embedding_count": 20_000,
        "embedding_dimensions": 768,
    },
    "duplicates-2k": {
        "people": 2_000,
        "embedding_count": 0,
        "embedding_dimensions": 0,
    },
    "duplicates-10k": {
        "people": 10_000,
        "embedding_count": 0,
        "embedding_dimensions": 0,
    },
}

GIVEN_NAMES = (
    "Ada",
    "Albert",
    "Alice",
    "Amos",
    "Anna",
    "Arthur",
    "Beatrice",
    "Benjamin",
    "Beth",
    "Carl",
    "Catherine",
    "Charles",
    "Clara",
    "Daniel",
    "Dorothy",
    "Edward",
    "Eleanor",
    "Elizabeth",
    "Emma",
    "Frank",
    "Frederick",
    "George",
    "Grace",
    "Hannah",
    "Henry",
    "Isaac",
    "Jacob",
    "James",
    "Jane",
    "John",
    "Joseph",
    "Katherine",
    "Laura",
    "Lillian",
    "Louis",
    "Margaret",
    "Martha",
    "Mary",
    "Nathan",
    "Nicholas",
    "Oliver",
    "Peter",
    "Rachel",
    "Rebecca",
    "Robert",
    "Ruth",
    "Samuel",
    "Sarah",
    "Thomas",
    "William",
)

NAME_VARIANTS = {
    "Katherine": "Catherine",
    "Catherine": "Katherine",
    "Elizabeth": "Elisabeth",
    "Elisabeth": "Elizabeth",
    "William": "Willam",
    "Willam": "William",
    "Robert": "Roberto",
    "Roberto": "Robert",
    "Margaret": "Margret",
    "Margret": "Margaret",
    "John": "Jon",
    "Jon": "John",
}

SURNAMES = (
    "Smith",
    "Johnson",
    "Williams",
    "Brown",
    "Jones",
    "Miller",
    "Davis",
    "Wilson",
    "Anderson",
    "Thomas",
    "Taylor",
    "Moore",
    "Martin",
    "Jackson",
    "Thompson",
    "White",
    "Harris",
    "Clark",
    "Lewis",
    "Robinson",
    "Walker",
    "Hall",
    "Allen",
    "Young",
    "King",
    "Wright",
    "Scott",
    "Green",
    "Baker",
    "Adams",
    "Nelson",
    "Carter",
    "Mitchell",
    "Turner",
    "Parker",
    "Evans",
    "Edwards",
    "Collins",
    "Stewart",
    "Morris",
)

PLACE_NAMES = (
    "Boston",
    "Cambridge",
    "Salem",
    "Concord",
    "Lexington",
    "Worcester",
    "Springfield",
    "Hartford",
    "New Haven",
    "Portland",
    "Providence",
    "Albany",
    "New York",
    "Philadelphia",
    "Charleston",
    "Richmond",
    "London",
    "Bristol",
    "York",
    "Norwich",
    "Dublin",
    "Cork",
    "Edinburgh",
    "Glasgow",
    "Paris",
    "Lyon",
)

SOURCE_TEMPLATES = (
    "Vital records of {place}",
    "Census of {place}, {year}",
    "Parish register of {place}",
    "Probate records for {place} County",
    "{place} Gazette archive",
    "Family Bible of the {surname} family",
    "Land deeds of {place}",
    "Passenger lists arriving at {place}",
)


def _total_header(response: Any) -> int | None:
    raw = response.headers.get("X-Total-Count")
    return int(raw) if raw and raw.isdigit() else None


def _json_line(record: dict[str, Any]) -> bytes:
    return (
        json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        + "\n"
    ).encode("utf-8")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _unit_interval(seed: int, namespace: str, index: int) -> float:
    """Deterministic pseudo-random value in [0, 1), independent of hash()."""

    digest = hashlib.sha256(f"{seed}:{namespace}:{index}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / float(1 << 64)


def _flag(seed: int, namespace: str, index: int, rate: float) -> bool:
    if rate <= 0:
        return False
    if rate >= 1:
        return True
    return _unit_interval(seed, namespace, index) < rate


def _rng(seed: int, namespace: str, index: int) -> random.Random:
    return random.Random(f"{seed}:{namespace}:{index}")


@dataclass(frozen=True, slots=True)
class TreeSpec:
    """Resolved description of a synthetic tree.

    ``None`` count fields are filled from the named profile in
    ``__post_init__``.  Explicit values scale the corresponding type while
    leaving the remaining profile defaults intact.
    """

    profile: str = "ci"
    seed: int = DEFAULT_SEED
    people: int | None = None
    families: int | None = None
    places: int | None = None
    sources: int | None = None
    citations: int | None = None
    notes: int | None = None
    media: int | None = None
    repositories: int | None = None
    tags: int | None = None
    private_rate: float = 0.03
    living_rate: float = 0.35
    duplicate_rate: float = 0.01
    surname_skew: float = 0.65
    notes_per_person: float = 0.25
    citations_per_event: float = 0.5
    dangling_rate: float = 0.02
    embedding_count: int | None = None
    embedding_dimensions: int | None = None

    def __post_init__(self) -> None:
        if self.profile not in PROFILE_DEFAULTS:
            raise ValueError(f"Unknown benchmark profile: {self.profile}")
        base = PROFILE_DEFAULTS[self.profile]
        people = int(self.people if self.people is not None else base["people"])
        if people < 2:
            raise ValueError("people must be at least 2")
        for name in (
            "private_rate",
            "living_rate",
            "duplicate_rate",
            "surname_skew",
            "dangling_rate",
        ):
            value = float(getattr(self, name))
            if not 0.0 <= value <= 1.0:
                raise ValueError(f"{name} must be between 0 and 1")
        if self.notes_per_person < 0 or self.citations_per_event < 0:
            raise ValueError("notes_per_person/citations_per_event must be >= 0")

        families = (
            int(self.families)
            if self.families is not None
            else max(1, people * 45 // 100)
        )
        places = int(self.places) if self.places is not None else max(5, people // 20)
        sources = (
            int(self.sources) if self.sources is not None else max(3, people // 40)
        )
        citations = (
            int(self.citations) if self.citations is not None else max(10, people // 2)
        )
        notes = (
            int(self.notes)
            if self.notes is not None
            else int(people * self.notes_per_person)
        )
        media = int(self.media) if self.media is not None else max(2, people // 20)
        repositories = (
            int(self.repositories)
            if self.repositories is not None
            else max(2, people // 400)
        )
        tags = int(self.tags) if self.tags is not None else max(5, people // 100)
        embedding_count = (
            int(self.embedding_count)
            if self.embedding_count is not None
            else int(base["embedding_count"])
        )
        embedding_dimensions = (
            int(self.embedding_dimensions)
            if self.embedding_dimensions is not None
            else int(base["embedding_dimensions"])
        )
        if embedding_count < 0 or embedding_dimensions < 0:
            raise ValueError("embedding counts must be >= 0")
        if embedding_count and not embedding_dimensions:
            raise ValueError("embedding_dimensions is required when embeddings exist")
        for name, value in (
            ("families", families),
            ("places", places),
            ("sources", sources),
            ("citations", citations),
            ("notes", notes),
            ("media", media),
            ("repositories", repositories),
            ("tags", tags),
        ):
            if value < 0:
                raise ValueError(f"{name} must be >= 0")
        for name, value in (
            ("places", places),
            ("sources", sources),
            ("repositories", repositories),
        ):
            if value < 1:
                raise ValueError(f"{name} must be at least 1")

        object.__setattr__(self, "people", people)
        object.__setattr__(self, "families", families)
        object.__setattr__(self, "places", places)
        object.__setattr__(self, "sources", sources)
        object.__setattr__(self, "citations", citations)
        object.__setattr__(self, "notes", notes)
        object.__setattr__(self, "media", media)
        object.__setattr__(self, "repositories", repositories)
        object.__setattr__(self, "tags", tags)
        object.__setattr__(self, "embedding_count", embedding_count)
        object.__setattr__(self, "embedding_dimensions", embedding_dimensions)

    @classmethod
    def for_profile(cls, profile: str, **overrides: Any) -> TreeSpec:
        return cls(profile=profile, **overrides)

    def resolved_dict(self) -> dict[str, Any]:
        return asdict(self)


def _duplicate_layout(
    spec: TreeSpec,
) -> tuple[list[tuple[int, int]], list[tuple[int, int]], list[tuple[int, int]]]:
    """Return (exact, name-variant, same-name control) person index pairs."""

    people = int(spec.people or 0)
    pairs = min(int(people * float(spec.duplicate_rate)), people // 8)
    exact = [(index, people - 1 - index) for index in range(pairs)]
    variant = [(pairs + index, people - 1 - pairs - index) for index in range(pairs)]
    control = [
        (2 * pairs + index, people - 1 - 2 * pairs - index) for index in range(pairs)
    ]
    return exact, variant, control


@lru_cache(maxsize=16)
def _duplicate_sources(spec: TreeSpec) -> dict[int, tuple[int, str]]:
    exact, variant, control = _duplicate_layout(spec)
    sources: dict[int, tuple[int, str]] = {}
    for kind, pairs in (
        ("exact", exact),
        ("variant", variant),
        ("control", control),
    ):
        for source, target in pairs:
            sources[target] = (source, kind)
    return sources


@dataclass(frozen=True, slots=True)
class _Cluster:
    """A disconnected family/people island inside the synthetic graph."""

    index: int
    family_start: int
    family_count: int
    people_start: int
    people_count: int


@lru_cache(maxsize=16)
def _cluster_shape(spec: TreeSpec) -> tuple[int, int, int]:
    """Return (cluster count, families per cluster, people per cluster).

    Families and people are partitioned into small islands so scoped reads
    never traverse the whole tree.  The caps keep a cluster to at most 16
    families and 32 people in the normal profile ratios.
    """

    people = int(spec.people or 0)
    families = int(spec.families or 0)
    family_clusters = math.ceil(families / 16) if families else 0
    people_clusters = math.ceil(people / 32) if people else 0
    cluster_count = max(1, family_clusters, people_clusters)
    family_per = math.ceil(families / cluster_count) if families else 0
    people_per = math.ceil(people / cluster_count) if people else 0
    return cluster_count, family_per, people_per


def _cluster_for_family(spec: TreeSpec, index: int) -> tuple[_Cluster, int] | None:
    families = int(spec.families or 0)
    if index < 0 or index >= families:
        return None
    _count, family_per, people_per = _cluster_shape(spec)
    if family_per <= 0 or people_per <= 0:
        return None
    cluster_index = index // family_per
    family_start = cluster_index * family_per
    family_count = min(family_per, families - family_start)
    people_start = cluster_index * people_per
    people_count = min(people_per, int(spec.people or 0) - people_start)
    if family_count <= 0 or people_count <= 0:
        return None
    cluster = _Cluster(
        index=cluster_index,
        family_start=family_start,
        family_count=family_count,
        people_start=people_start,
        people_count=people_count,
    )
    return cluster, index - family_start


def _cluster_for_person(spec: TreeSpec, index: int) -> tuple[_Cluster, int] | None:
    people = int(spec.people or 0)
    if index < 0 or index >= people:
        return None
    _count, family_per, people_per = _cluster_shape(spec)
    if people_per <= 0:
        return None
    cluster_index = index // people_per
    people_start = cluster_index * people_per
    people_count = min(people_per, people - people_start)
    families = int(spec.families or 0)
    family_start = cluster_index * family_per
    family_count = min(family_per, families - family_start) if family_per else 0
    if people_count <= 0 or family_count < 0:
        return None
    cluster = _Cluster(
        index=cluster_index,
        family_start=family_start,
        family_count=family_count,
        people_start=people_start,
        people_count=people_count,
    )
    return cluster, index - people_start


def _father_local(cluster: _Cluster, local_family: int) -> int:
    return local_family % cluster.people_count


def _mother_local(cluster: _Cluster, local_family: int) -> int:
    return (local_family + cluster.family_count) % cluster.people_count


def _spouse_families_local(cluster: _Cluster, local_person: int) -> list[int]:
    if cluster.family_count <= 0:
        return []
    return [
        local_family
        for local_family in range(cluster.family_count)
        if local_person
        in {
            _father_local(cluster, local_family),
            _mother_local(cluster, local_family),
        }
    ]


def _parent_family_local(
    spec: TreeSpec, cluster: _Cluster, local_person: int
) -> int | None:
    """Choose a parent family inside the same cluster, avoiding spouse roles."""

    family_count = cluster.family_count
    if family_count <= 0:
        return None
    spouse_families = set(_spouse_families_local(cluster, local_person))
    if cluster.index == 0 and local_person < 12 and 0 not in spouse_families:
        # The family-group-sheet scenario needs a deliberately large family.
        return 0
    for step in range(1, family_count + 1):
        candidate = (local_person + step) % family_count
        if candidate not in spouse_families:
            return candidate
    return None


def _effective_living(spec: TreeSpec, index: int) -> bool:
    source, _kind = _duplicate_sources(spec).get(index, (index, ""))
    return _flag(spec.seed, "living", source, float(spec.living_rate))


def planned_counts(spec: TreeSpec) -> dict[str, int]:
    """Return object counts, including the derived event count."""

    people = int(spec.people or 0)
    families = int(spec.families or 0)
    duplicate_sources = _duplicate_sources(spec)
    living = 0
    for index in range(people):
        source = duplicate_sources.get(index, (index, ""))[0]
        if _flag(spec.seed, "living", source, float(spec.living_rate)):
            living += 1
    deaths = people - living
    return {
        "person": people,
        "family": families,
        "event": people + deaths + families,
        "place": int(spec.places or 0),
        "source": int(spec.sources or 0),
        "citation": int(spec.citations or 0),
        "note": int(spec.notes or 0),
        "media": int(spec.media or 0),
        "repository": int(spec.repositories or 0),
        "tag": int(spec.tags or 0),
    }


def _surname(rng: random.Random, skew: float) -> str:
    # Squaring/cubing a uniform value biases toward the common names at the
    # front of the fixed table, modelling surname skew without hash order.
    exponent = 1.0 + max(0.0, skew) * 2.0
    position = int((rng.random() ** exponent) * len(SURNAMES))
    return SURNAMES[min(position, len(SURNAMES) - 1)]


def _identity(spec: TreeSpec, index: int) -> dict[str, Any]:
    source, kind = _duplicate_sources(spec).get(index, (index, "base"))
    rng = _rng(spec.seed, "person-identity", source)
    given = GIVEN_NAMES[rng.randrange(len(GIVEN_NAMES))]
    surname = _surname(rng, float(spec.surname_skew))
    birth_year = 1850 + rng.randrange(140)
    birth_month = 1 + rng.randrange(12)
    birth_day = 1 + rng.randrange(28)
    death_year = birth_year + 45 + rng.randrange(50)
    place_index = rng.randrange(int(spec.places or 0))
    if kind == "variant":
        given = NAME_VARIANTS.get(given, given)
    if kind == "control":
        birth_year += 7
        death_year += 7
        place_index = (place_index + 1) % int(spec.places or 0)
    return {
        "given": given,
        "surname": surname,
        "birth_year": birth_year,
        "birth_month": birth_month,
        "birth_day": birth_day,
        "death_year": death_year,
        "place_index": place_index,
    }


def _date(year: int, month: int, day: int) -> dict[str, Any]:
    return {
        "dateval": [day, month, year, False],
        "sortval": year * 10000 + month * 100 + day,
        "text": "",
        "year": year,
    }


def _place_name(index: int) -> str:
    base = PLACE_NAMES[index % len(PLACE_NAMES)]
    cycle = index // len(PLACE_NAMES)
    return base if cycle == 0 else f"{base} {cycle}"


def _source_title(spec: TreeSpec, index: int) -> str:
    rng = _rng(spec.seed, "source-title", index)
    template = SOURCE_TEMPLATES[index % len(SOURCE_TEMPLATES)]
    return template.format(
        place=_place_name(rng.randrange(int(spec.places or 0))),
        year=1850 + rng.randrange(150),
        surname=SURNAMES[rng.randrange(len(SURNAMES))],
    )


def _person_record(
    spec: TreeSpec,
    counts: dict[str, int],
    index: int,
    death_slot: int,
) -> dict[str, Any]:
    people = int(spec.people or 0)
    citations = counts["citation"]
    notes = counts["note"]
    media = counts["media"]
    identity = _identity(spec, index)
    living = _effective_living(spec, index)
    private = _flag(spec.seed, "private:person", index, float(spec.private_rate))
    handle = f"p{index:08d}"
    birth_handle = f"e{index:08d}"
    death_handle = None if living else f"e{people + death_slot:08d}"

    event_refs = [{"ref": birth_handle, "role": "Primary"}]
    if death_handle is not None:
        event_refs.append({"ref": death_handle, "role": "Primary"})
    if _flag(spec.seed, "dangling:person-event", index, float(spec.dangling_rate)):
        event_refs.append({"ref": f"missing_event_{index % 5}", "role": "Primary"})

    spouse_families: list[str] = []
    parent_family: str | None = None
    cluster_info = _cluster_for_person(spec, index)
    if cluster_info is not None:
        cluster, local_person = cluster_info
        if cluster.family_count:
            spouse_families = [
                f"f{cluster.family_start + local_family:08d}"
                for local_family in _spouse_families_local(cluster, local_person)
            ]
            parent_local = _parent_family_local(spec, cluster, local_person)
            if parent_local is not None:
                parent_family = f"f{cluster.family_start + parent_local:08d}"

    person_citations: list[str] = []
    if citations and index % 3 == 0:
        person_citations.append(f"c{(index * 7) % citations:08d}")
    name_citations: list[str] = []
    if citations and index % 4 == 0:
        name_citations.append(f"c{(index * 11 + 1) % citations:08d}")
    note_handles = [f"n{note_index:08d}" for note_index in range(index, notes, people)]
    media_refs = [
        {"ref": f"m{media_index:08d}", "citation_list": []}
        for media_index in range(index, media, people)
    ]
    person_refs: list[dict[str, Any]] = []
    if _flag(spec.seed, "dangling:person-ref", index, float(spec.dangling_rate)):
        person_refs.append(
            {
                "ref": f"missing_person_{index % 5}",
                "rel": "Friend",
                "citation_list": [],
            }
        )

    birth_date = _date(
        identity["birth_year"],
        identity["birth_month"],
        identity["birth_day"],
    )
    death_date = _date(identity["death_year"], 6, 15)
    place_name = _place_name(identity["place_index"])
    profile: dict[str, Any] = {
        "birth": {"date": birth_date, "place_name": place_name},
    }
    if not living:
        profile["death"] = {"date": death_date, "place_name": place_name}

    return {
        "_class": "Person",
        "handle": handle,
        "gramps_id": f"I{index + 1:08d}",
        "gender": 1 if index % 2 == 0 else 0,
        "private": private,
        "primary_name": {
            "first_name": identity["given"],
            "surname_list": [{"surname": identity["surname"]}],
            "citation_list": name_citations,
        },
        "alternate_names": [],
        "event_ref_list": event_refs,
        "family_list": spouse_families,
        "parent_family_list": [parent_family] if parent_family else [],
        "citation_list": person_citations,
        "note_list": note_handles,
        "media_list": media_refs,
        "attribute_list": [
            {
                "type": "Occupation",
                "value": ("Farmer", "Teacher", "Clerk", "Merchant")[index % 4],
                "citation_list": [],
            }
        ],
        "address_list": [],
        "person_ref_list": person_refs,
        "lds_ord_list": [],
        "profile": profile,
    }


def _family_record(
    spec: TreeSpec,
    counts: dict[str, int],
    index: int,
) -> dict[str, Any]:
    families = int(spec.families or 0)
    citations = counts["citation"]
    notes = counts["note"]
    cluster_info = _cluster_for_family(spec, index)
    if cluster_info is None:
        raise ValueError(f"family index {index} has no cluster")
    cluster, local_family = cluster_info
    father_local = _father_local(cluster, local_family)
    mother_local = _mother_local(cluster, local_family)
    father = f"p{cluster.people_start + father_local:08d}"
    mother = f"p{cluster.people_start + mother_local:08d}"
    children = [
        cluster.people_start + local_person
        for local_person in range(cluster.people_count)
        if _parent_family_local(spec, cluster, local_person) == local_family
    ]
    child_refs = []
    for child in children:
        child_citations = []
        if citations and child % 5 == 0:
            child_citations.append(f"c{(child * 13) % citations:08d}")
        child_refs.append(
            {
                "ref": f"p{child:08d}",
                "citation_list": child_citations,
                "note_list": [],
            }
        )
    if _flag(spec.seed, "dangling:family-child", index, float(spec.dangling_rate)):
        child_refs.append(
            {
                "ref": f"missing_person_{index % 5}",
                "citation_list": [],
                "note_list": [],
            }
        )
    family_citations = []
    if citations and index % 2 == 0:
        family_citations.append(f"c{(index * 3) % citations:08d}")
    note_handles = [f"n{index:08d}"] if index < notes else []
    return {
        "_class": "Family",
        "handle": f"f{index:08d}",
        "gramps_id": f"F{index + 1:08d}",
        "type": "Married",
        "private": _flag(spec.seed, "private:family", index, float(spec.private_rate)),
        "father_handle": father,
        "mother_handle": mother,
        "child_ref_list": child_refs,
        "event_ref_list": [
            {
                "ref": f"e{counts['person'] + (counts['event'] - counts['person'] - families) + index:08d}",
                "role": "Family",
            }
        ],
        "citation_list": family_citations,
        "note_list": note_handles,
        "attribute_list": [],
        "lds_ord_list": [],
        "media_list": [],
    }


def _event_record(
    spec: TreeSpec,
    counts: dict[str, int],
    index: int,
    death_people: list[int],
) -> dict[str, Any]:
    people = counts["person"]
    deaths = len(death_people)
    citations = counts["citation"]
    notes = counts["note"]
    if index < people:
        person_index = index
        event_type = "Birth"
        identity = _identity(spec, person_index)
        year, month, day = (
            identity["birth_year"],
            identity["birth_month"],
            identity["birth_day"],
        )
    elif index < people + deaths:
        person_index = death_people[index - people]
        event_type = "Death"
        identity = _identity(spec, person_index)
        year, month, day = identity["death_year"], 6, 15
    else:
        family_index = index - people - deaths
        person_index = family_index
        event_type = "Marriage"
        identity = _identity(spec, family_index)
        year, month, day = identity["birth_year"] + 22, 6, 1
    place_index = (person_index * 7 + index) % int(spec.places or 0)
    place_handle = f"pl{place_index:08d}"
    if _flag(spec.seed, "dangling:event-place", index, float(spec.dangling_rate)):
        place_handle = f"missing_place_{index % 5}"
    event_citations: list[str] = []
    if citations:
        rate = float(spec.citations_per_event)
        whole = int(rate)
        fraction = rate - whole
        citation_count = whole
        if fraction and _flag(spec.seed, "citation:event", index, fraction):
            citation_count += 1
        for offset in range(citation_count):
            event_citations.append(
                f"c{(index * max(1, citation_count) + offset) % citations:08d}"
            )
    note_handles = [f"n{index:08d}"] if index < notes else []
    return {
        "_class": "Event",
        "handle": f"e{index:08d}",
        "gramps_id": f"E{index + 1:08d}",
        "type": event_type,
        "private": _flag(spec.seed, "private:event", index, float(spec.private_rate)),
        "date": _date(year, month, day),
        "description": f"{event_type} of {identity['given']} {identity['surname']}",
        "place": place_handle,
        "citation_list": event_citations,
        "note_list": note_handles,
        "media_list": [],
        "attribute_list": [],
        "profile": {
            "place_name": _place_name(place_index),
        },
    }


def _place_record(spec: TreeSpec, index: int) -> dict[str, Any]:
    pairs = min(
        int(int(spec.people or 0) * float(spec.duplicate_rate)),
        int(spec.places or 0) // 4,
    )
    source = index
    if index >= int(spec.places or 0) - pairs and pairs > 0:
        source = int(spec.places or 0) - 1 - index
    name = _place_name(source)
    return {
        "_class": "Place",
        "handle": f"pl{index:08d}",
        "gramps_id": f"P{index + 1:08d}",
        "private": _flag(spec.seed, "private:place", index, float(spec.private_rate)),
        "name": {"value": name},
        "title": name,
        "place_type": "City",
        "lat": f"{40 + source % 10}.0000",
        "long": f"{-70 - source % 10}.0000",
        "citation_list": [],
        "media_list": [],
        "note_list": [],
    }


def _source_record(spec: TreeSpec, index: int) -> dict[str, Any]:
    pairs = min(
        int(int(spec.people or 0) * float(spec.duplicate_rate)),
        int(spec.sources or 0) // 4,
    )
    source = index
    if index >= int(spec.sources or 0) - pairs and pairs > 0:
        source = int(spec.sources or 0) - 1 - index
    title = _source_title(spec, source)
    return {
        "_class": "Source",
        "handle": f"s{index:08d}",
        "gramps_id": f"S{index + 1:08d}",
        "private": _flag(spec.seed, "private:source", index, float(spec.private_rate)),
        "title": title,
        "author": f"Author {source % 17}",
        "pubinfo": f"Published {1850 + source % 150}",
        "abbrev": f"SRC{source:04d}",
        "reporef_list": [{"ref": f"r{index % int(spec.repositories or 0):08d}"}],
        "note_list": [],
        "media_list": [],
    }


def _citation_record(spec: TreeSpec, index: int) -> dict[str, Any]:
    sources = int(spec.sources or 0)
    source_handle = f"s{index % sources:08d}"
    if _flag(spec.seed, "dangling:citation-source", index, float(spec.dangling_rate)):
        source_handle = f"missing_source_{index % 5}"
    return {
        "_class": "Citation",
        "handle": f"c{index:08d}",
        "gramps_id": f"C{index + 1:08d}",
        "private": _flag(
            spec.seed, "private:citation", index, float(spec.private_rate)
        ),
        "source_handle": source_handle,
        "page": f"page {index % 97 + 1}",
        "confidence": index % 5,
        "note_list": [],
        "media_list": [],
    }


def _note_record(spec: TreeSpec, index: int) -> dict[str, Any]:
    from gramps_mcp.research_log import MARKER, build_entry, render_entry

    if index % 10 == 0:
        entry = build_entry(
            objective=f"Trace the origins of person {index:08d}",
            result=("found", "not_found", "inconclusive", "partial")[index % 4],
            findings="Located a candidate in the synthetic census.",
            conclusion="Needs primary-source confirmation.",
            next_steps=["Review the parish register"],
            researcher="Benchmark Generator",
            search_date="2024-01-01",
            entry_id=f"{spec.seed:08x}{index:016x}",
            created_at="2024-01-01T00:00:00+00:00",
        )
        text = render_entry(entry)
        note_type = "Research log"
    elif index % 37 == 0:
        text = f"Research log: malformed\n\n{MARKER}\n{{not valid json"
        note_type = "Research log"
    else:
        text = (
            f"Note {index}: synthetic research note about the "
            f"{_place_name(index)} branch."
        )
        note_type = "General"
    return {
        "_class": "Note",
        "handle": f"n{index:08d}",
        "gramps_id": f"N{index + 1:08d}",
        "private": _flag(spec.seed, "private:note", index, float(spec.private_rate)),
        "type": note_type,
        "text": {"string": text},
    }


def _media_record(spec: TreeSpec, index: int) -> dict[str, Any]:
    checksum = hashlib.sha256(f"{spec.seed}:media:{index}".encode("utf-8")).hexdigest()[
        :16
    ]
    return {
        "_class": "Media",
        "handle": f"m{index:08d}",
        "gramps_id": f"M{index + 1:08d}",
        "private": _flag(spec.seed, "private:media", index, float(spec.private_rate)),
        "desc": f"Photograph {index}",
        "path": f"/media/item_{index:08d}.jpg",
        "mime": "image/jpeg",
        "checksum": checksum,
        "citation_list": [],
        "note_list": [],
    }


def _repository_record(spec: TreeSpec, index: int) -> dict[str, Any]:
    return {
        "_class": "Repository",
        "handle": f"r{index:08d}",
        "gramps_id": f"R{index + 1:08d}",
        "private": _flag(
            spec.seed, "private:repository", index, float(spec.private_rate)
        ),
        "name": f"Archive {index} ({_place_name(index)})",
        "type": "Library",
        "note_list": [],
    }


def _tag_record(spec: TreeSpec, index: int) -> dict[str, Any]:
    return {
        "_class": "Tag",
        "handle": f"t{index:08d}",
        "name": f"Tag {index}",
        "color": ("#ff0000", "#00aa00", "#0000ff", "#aa5500")[index % 4],
    }


def _records_for_type(
    spec: TreeSpec,
    counts: dict[str, int],
    object_type: str,
    death_people: list[int],
) -> Iterator[dict[str, Any]]:
    if object_type == "person":
        death_slots: dict[int, int] = {}
        slot = 0
        duplicate_sources = _duplicate_sources(spec)
        for index in range(counts["person"]):
            source = duplicate_sources.get(index, (index, ""))[0]
            if _flag(spec.seed, "living", source, float(spec.living_rate)):
                death_slots[index] = -1
            else:
                death_slots[index] = slot
                slot += 1
        for index in range(counts["person"]):
            yield _person_record(spec, counts, index, death_slots[index])
        return
    if object_type == "family":
        for index in range(counts["family"]):
            yield _family_record(spec, counts, index)
        return
    if object_type == "event":
        for index in range(counts["event"]):
            yield _event_record(spec, counts, index, death_people)
        return
    if object_type == "place":
        for index in range(counts["place"]):
            yield _place_record(spec, index)
        return
    if object_type == "source":
        for index in range(counts["source"]):
            yield _source_record(spec, index)
        return
    if object_type == "citation":
        for index in range(counts["citation"]):
            yield _citation_record(spec, index)
        return
    if object_type == "note":
        for index in range(counts["note"]):
            yield _note_record(spec, index)
        return
    if object_type == "media":
        for index in range(counts["media"]):
            yield _media_record(spec, index)
        return
    if object_type == "repository":
        for index in range(counts["repository"]):
            yield _repository_record(spec, index)
        return
    if object_type == "tag":
        for index in range(counts["tag"]):
            yield _tag_record(spec, index)
        return
    raise ValueError(f"Unknown object type: {object_type}")


def _expected_pairs(spec: TreeSpec, counts: dict[str, int]) -> dict[str, Any]:
    exact, variant, _control = _duplicate_layout(spec)
    person_pairs = [[f"p{left:08d}", f"p{right:08d}"] for left, right in exact] + [
        [f"p{left:08d}", f"p{right:08d}"] for left, right in variant
    ]
    place_pair_count = min(
        int(int(spec.people or 0) * float(spec.duplicate_rate)),
        counts["place"] // 4,
    )
    place_pairs = [
        [f"pl{index:08d}", f"pl{counts['place'] - 1 - index:08d}"]
        for index in range(place_pair_count)
    ]
    source_pair_count = min(
        int(int(spec.people or 0) * float(spec.duplicate_rate)),
        counts["source"] // 4,
    )
    source_pairs = [
        [f"s{index:08d}", f"s{counts['source'] - 1 - index:08d}"]
        for index in range(source_pair_count)
    ]
    control_pairs = [
        [f"p{left:08d}", f"p{right:08d}"] for left, right in _duplicate_layout(spec)[2]
    ]
    return {
        "person": person_pairs,
        "place": place_pairs,
        "source": source_pairs,
        "media": [],
        "family": [],
        "controls": control_pairs,
    }


def _planted_summary(spec: TreeSpec, counts: dict[str, int]) -> dict[str, Any]:
    prefixes = {
        "person": "p",
        "family": "f",
        "event": "e",
        "place": "pl",
        "source": "s",
        "citation": "c",
        "note": "n",
        "media": "m",
        "repository": "r",
    }
    private_rate = float(spec.private_rate)
    private_handles: dict[str, list[str]] = {}
    for object_type, prefix in prefixes.items():
        handles: list[str] = []
        if private_rate > 0:
            for index in range(counts[object_type]):
                if _flag(
                    spec.seed,
                    f"private:{object_type}",
                    index,
                    private_rate,
                ):
                    handles.append(f"{prefix}{index:08d}")
                    if len(handles) >= 20:
                        break
        private_handles[object_type] = handles

    missing_examples: list[str] = []
    dangling_rate = float(spec.dangling_rate)

    def first_flagged(namespace: str, count: int) -> int | None:
        if dangling_rate <= 0:
            return None
        for index in range(count):
            if _flag(spec.seed, namespace, index, dangling_rate):
                return index
        return None

    person_event = first_flagged("dangling:person-event", counts["person"])
    if person_event is not None:
        missing_examples.append(f"missing_event_{person_event % 5}")
    family_child = first_flagged("dangling:family-child", counts["family"])
    if family_child is not None:
        missing_examples.append(f"missing_person_{family_child % 5}")
    person_ref = first_flagged("dangling:person-ref", counts["person"])
    if person_ref is not None:
        example = f"missing_person_{person_ref % 5}"
        if example not in missing_examples:
            missing_examples.append(example)
    event_place = first_flagged("dangling:event-place", counts["event"])
    if event_place is not None:
        missing_examples.append(f"missing_place_{event_place % 5}")
    citation_source = first_flagged("dangling:citation-source", counts["citation"])
    if citation_source is not None:
        missing_examples.append(f"missing_source_{citation_source % 5}")

    valid_notes = len(range(0, counts["note"], 10))
    malformed_notes = len(
        [
            index
            for index in range(counts["note"])
            if index % 10 != 0 and index % 37 == 0
        ]
    )
    return {
        "private_handles": private_handles,
        "missing_reference_examples": missing_examples,
        "research_log_notes": {
            "valid": valid_notes,
            "malformed": malformed_notes,
        },
    }


@dataclass(slots=True)
class SyntheticTree:
    """A generated tree on disk with its manifest and lazy record access."""

    spec: TreeSpec
    directory: Path
    manifest: dict[str, Any]

    @classmethod
    def load(cls, directory: str | Path) -> SyntheticTree:
        path = Path(directory)
        manifest = json.loads((path / "manifest.json").read_text("utf-8"))
        spec = TreeSpec(**manifest["spec"])
        return cls(spec=spec, directory=path, manifest=manifest)

    def path_for(self, object_type: str) -> Path:
        return self.directory / f"{object_type}.jsonl"

    def iter_records(self, object_type: str) -> Iterator[dict[str, Any]]:
        with self.path_for(object_type).open("r", encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    yield json.loads(line)

    def records(self, object_type: str) -> list[dict[str, Any]]:
        return list(self.iter_records(object_type))

    def get(self, object_type: str, handle: str) -> dict[str, Any] | None:
        for record in self.iter_records(object_type):
            if record.get("handle") == handle:
                return record
        return None

    def expected_pairs(self, object_type: str = "person") -> list[list[str]]:
        pairs = self.manifest.get("expected_duplicate_pairs", {})
        return [list(pair) for pair in pairs.get(object_type, [])]

    def verify(self) -> bool:
        files = self.manifest.get("files", {})
        for name, info in files.items():
            path = self.directory / name
            if not path.is_file():
                return False
            if path.stat().st_size != info["bytes"]:
                return False
            if _sha256(path) != info["sha256"]:
                return False
        return True

    def write_gramps_json(self, path: str | Path) -> Path:
        """Write an optional flat Gramps-JSON-style export for real seeding."""

        destination = Path(path)
        with destination.open("w", encoding="utf-8") as handle:
            handle.write("[")
            first = True
            for object_type in OBJECT_TYPES:
                for record in self.iter_records(object_type):
                    if not first:
                        handle.write(",")
                    handle.write(
                        json.dumps(
                            record,
                            sort_keys=True,
                            separators=(",", ":"),
                            ensure_ascii=False,
                        )
                    )
                    first = False
            handle.write("]\n")
        return destination


class RecordStore:
    """Bounded-memory random access to generated JSONL records.

    Small/medium trees are eagerly loaded for benchmark speed.  Large trees
    keep only handle/offset indexes and read individual JSONL rows on demand.
    """

    EAGER_LIMIT = 60_000

    def __init__(self, tree: SyntheticTree, *, eager_limit: int | None = None):
        self.tree = tree
        self.counts = {
            key: int(value) for key, value in tree.manifest["counts"].items()
        }
        limit = self.EAGER_LIMIT if eager_limit is None else eager_limit
        self.eager = sum(self.counts.values()) <= limit
        self._data: dict[str, dict[str, dict[str, Any]]] = {}
        self._order: dict[str, list[str]] = {}
        self._handles: dict[str, list[str]] = {}
        self._offsets: dict[str, list[int]] = {}
        self._handle_index: dict[str, dict[str, int]] = {}
        self._gramps_index: dict[str, dict[str, str]] = {}
        if self.eager:
            self._load_eager()
        else:
            self._build_indexes()

    def _load_eager(self) -> None:
        for object_type in OBJECT_TYPES:
            records: dict[str, dict[str, Any]] = {}
            order: list[str] = []
            for record in self.tree.iter_records(object_type):
                handle = str(record["handle"])
                records[handle] = record
                order.append(handle)
            self._data[object_type] = records
            self._order[object_type] = order
            self._gramps_index[object_type] = {
                str(record.get("gramps_id")): handle
                for handle, record in records.items()
                if record.get("gramps_id")
            }

    def _build_indexes(self) -> None:
        for object_type in OBJECT_TYPES:
            handles: list[str] = []
            offsets: list[int] = []
            gramps_ids: dict[str, str] = {}
            offset = 0
            with self.tree.path_for(object_type).open("rb") as handle:
                for line in handle:
                    record = json.loads(line)
                    record_handle = str(record["handle"])
                    handles.append(record_handle)
                    offsets.append(offset)
                    gramps_id = record.get("gramps_id")
                    if isinstance(gramps_id, str):
                        gramps_ids[gramps_id] = record_handle
                    offset += len(line)
            self._handles[object_type] = handles
            self._offsets[object_type] = offsets
            self._handle_index[object_type] = {
                handle: index for index, handle in enumerate(handles)
            }
            self._gramps_index[object_type] = gramps_ids

    def handles(self, object_type: str) -> list[str]:
        if self.eager:
            return list(self._order[object_type])
        return list(self._handles[object_type])

    def get(self, object_type: str, handle: str) -> dict[str, Any] | None:
        if self.eager:
            return self._data[object_type].get(handle)
        index = self._handle_index[object_type].get(handle)
        if index is None:
            return None
        with self.tree.path_for(object_type).open("rb") as source:
            source.seek(self._offsets[object_type][index])
            line = source.readline()
        return json.loads(line)

    def get_by_gramps_id(
        self, object_type: str, gramps_id: str
    ) -> dict[str, Any] | None:
        handle = self._gramps_index.get(object_type, {}).get(gramps_id)
        if handle is None:
            return None
        return self.get(object_type, handle)

    def iter_type(self, object_type: str) -> Iterator[dict[str, Any]]:
        if self.eager:
            records = self._data[object_type]
            for handle in self._order[object_type]:
                yield records[handle]
            return
        yield from self.tree.iter_records(object_type)


def generate(spec: TreeSpec, output_dir: str | Path | None = None) -> SyntheticTree:
    """Generate a deterministic synthetic tree and its manifest.

    ``output_dir`` should be a temporary directory in tests and benchmarks.
    If omitted, a fresh temporary directory is created.
    """

    directory = (
        Path(output_dir)
        if output_dir is not None
        else Path(tempfile.mkdtemp(prefix="gramps-synthetic-"))
    )
    directory.mkdir(parents=True, exist_ok=True)
    counts = planned_counts(spec)
    death_people = [
        index for index in range(counts["person"]) if not _effective_living(spec, index)
    ]

    files: dict[str, dict[str, Any]] = {}
    for object_type in OBJECT_TYPES:
        filename = f"{object_type}.jsonl"
        path = directory / filename
        digest = hashlib.sha256()
        records = 0
        size = 0
        with path.open("wb") as handle:
            for record in _records_for_type(spec, counts, object_type, death_people):
                payload = _json_line(record)
                handle.write(payload)
                digest.update(payload)
                records += 1
                size += len(payload)
        if records != counts[object_type]:
            raise AssertionError(
                f"{object_type}: emitted {records}, expected {counts[object_type]}"
            )
        files[filename] = {
            "sha256": digest.hexdigest(),
            "bytes": size,
            "records": records,
        }

    manifest: dict[str, Any] = {
        "generator": GENERATOR_NAME,
        "generator_version": GENERATOR_VERSION,
        "profile": spec.profile,
        "seed": spec.seed,
        "spec": spec.resolved_dict(),
        "counts": counts,
        "embeddings": {
            "count": int(spec.embedding_count or 0),
            "dimensions": int(spec.embedding_dimensions or 0),
        },
        "files": files,
        "expected_duplicate_pairs": _expected_pairs(spec, counts),
        "planted": _planted_summary(spec, counts),
    }
    (directory / "manifest.json").write_text(
        json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return SyntheticTree(spec=spec, directory=directory, manifest=manifest)


class SyntheticApi:
    """In-process Gramps Web fixture backed by a :class:`SyntheticTree`.

    It serves the subset of the API used by the MCP tools, records every
    request, and can be mounted on ``httpx.MockTransport`` or a loopback
    HTTP server.
    """

    def __init__(
        self,
        tree: SyntheticTree,
        *,
        latency_ms: float = 0.0,
        eager_limit: int | None = None,
    ) -> None:
        self.tree = tree
        self.store = RecordStore(tree, eager_limit=eager_limit)
        self.latency_ms = max(0.0, float(latency_ms))
        self.requests: list[dict[str, Any]] = []
        self.embedding_requests = 0
        self._in_flight = 0
        self.max_in_flight = 0
        self._living_cache: dict[str, bool] = {}
        self._death_cache: dict[str, dict[str, Any] | None] = {}

    # -- request recording -------------------------------------------------
    def reset(self) -> None:
        self.requests.clear()
        self.embedding_requests = 0
        self.max_in_flight = 0

    def patch_record(
        self,
        object_type: str,
        handle: str,
        updates: dict[str, Any],
    ) -> dict[str, Any]:
        """Mutate an eagerly loaded record for changed-incremental scenarios."""

        if not self.store.eager:
            raise RuntimeError("patch_record requires an eagerly loaded synthetic tree")
        record = self.store.get(object_type, handle)
        if record is None:
            raise KeyError(f"{object_type}/{handle}")
        record.update(updates)
        return record

    def _record(
        self,
        method: str,
        path: str,
        params: dict[str, Any],
        status: int,
        request_bytes: int,
        response_bytes: int,
        duration_ms: float,
        total: int | None = None,
        body_sha256: str = "",
    ) -> None:
        self.requests.append(
            {
                "method": method,
                "path": path,
                "params": params,
                "status": status,
                "request_bytes": request_bytes,
                "response_bytes": response_bytes,
                "duration_ms": duration_ms,
                "total": total,
                "body_sha256": body_sha256,
            }
        )

    # -- HTTP entry points -------------------------------------------------
    async def handle_async(self, request: Any) -> Any:
        import asyncio
        import time

        self._in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self._in_flight)
        started = time.perf_counter()
        try:
            if self.latency_ms:
                await asyncio.sleep(self.latency_ms / 1000.0)
            response = self._dispatch(request)
        finally:
            self._in_flight -= 1
        duration_ms = (time.perf_counter() - started) * 1000.0
        body = request.content
        self._record(
            request.method,
            request.url.path,
            dict(request.url.params),
            response.status_code,
            len(body),
            len(response.content),
            duration_ms,
            _total_header(response),
            hashlib.sha256(body).hexdigest() if body else "",
        )
        return response

    def handle_sync(self, request: Any) -> Any:
        import time

        self._in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self._in_flight)
        started = time.perf_counter()
        try:
            if self.latency_ms:
                time.sleep(self.latency_ms / 1000.0)
            response = self._dispatch(request)
        finally:
            self._in_flight -= 1
        duration_ms = (time.perf_counter() - started) * 1000.0
        body = request.content
        self._record(
            request.method,
            request.url.path,
            dict(request.url.params),
            response.status_code,
            len(body),
            len(response.content),
            duration_ms,
            _total_header(response),
            hashlib.sha256(body).hexdigest() if body else "",
        )
        return response

    # -- response helpers --------------------------------------------------
    @staticmethod
    def _json_response(
        payload: Any,
        *,
        status: int = 200,
        total: int | None = None,
        etag: str | None = None,
    ) -> Any:
        import httpx

        headers: dict[str, str] = {}
        if total is not None:
            headers["X-Total-Count"] = str(total)
        if etag is not None:
            headers["ETag"] = etag
        return httpx.Response(
            status,
            json=payload,
            headers=headers,
        )

    @staticmethod
    def _project(record: dict[str, Any], keys: str | None) -> dict[str, Any]:
        if not keys:
            return record
        selected = [key.strip() for key in keys.split(",") if key.strip()]
        return {key: record[key] for key in selected if key in record}

    @staticmethod
    def _page_params(params: dict[str, str], total: int) -> tuple[int, int]:
        try:
            page = max(1, int(params.get("page", "1")))
        except ValueError:
            page = 1
        try:
            pagesize = int(params.get("pagesize", "50"))
        except ValueError:
            pagesize = 50
        pagesize = max(0, pagesize)
        return page, pagesize

    def _list_records(
        self, object_type: str, params: dict[str, str]
    ) -> tuple[list[dict[str, Any]], int]:
        records = self.store.iter_type(object_type)
        handles_param = params.get("handles")
        if handles_param:
            wanted = [item for item in handles_param.split(",") if item]
            selected = []
            for handle in wanted:
                record = self.store.get(object_type, handle)
                if record is not None:
                    selected.append(record)
            return selected, len(selected)
        gramps_id = params.get("gramps_id")
        if gramps_id:
            record = self.store.get_by_gramps_id(object_type, gramps_id)
            return ([record] if record is not None else []), 1 if record else 0
        rules = params.get("rules")
        if rules and object_type == "person":
            selected = self._rule_people(rules)
            return selected, len(selected)
        items = list(records)
        return items, len(items)

    def _rule_people(self, raw_rules: str) -> list[dict[str, Any]]:
        try:
            payload = json.loads(raw_rules)
        except ValueError:
            return []
        values: list[Any] = []
        stack = [payload]
        while stack:
            current = stack.pop()
            if isinstance(current, dict):
                if isinstance(current.get("values"), list):
                    values.extend(current["values"])
                stack.extend(current.values())
            elif isinstance(current, list):
                stack.extend(current)
        root_index = 0
        for value in values:
            if isinstance(value, str) and value.startswith("I"):
                try:
                    root_index = int(value[1:]) - 1
                except ValueError:
                    pass
        # Rule evaluation is approximated by returning the root's
        # disconnected cluster.  This keeps scoped reads bounded even on
        # the large profile.
        cluster_info = _cluster_for_person(self.tree.spec, root_index)
        if cluster_info is None:
            return []
        cluster, _local = cluster_info
        handles = self.store.handles("person")[
            cluster.people_start : cluster.people_start + cluster.people_count
        ]
        return [
            record
            for record in (self.store.get("person", handle) for handle in handles)
            if record is not None
        ]

    def _person_event(
        self, person: dict[str, Any], event_type: str
    ) -> dict[str, Any] | None:
        for ref in person.get("event_ref_list") or []:
            if not isinstance(ref, dict):
                continue
            event = self.store.get("event", str(ref.get("ref") or ""))
            if event is not None and event.get("type") == event_type:
                return event
        return None

    def _living(self, handle: str) -> bool:
        if handle in self._living_cache:
            return self._living_cache[handle]
        person = self.store.get("person", handle)
        living = True
        if person is not None:
            living = self._person_event(person, "Death") is None
        self._living_cache[handle] = living
        return living

    def _death_payload(self, handle: str) -> dict[str, Any] | None:
        if handle in self._death_cache:
            return self._death_cache[handle]
        person = self.store.get("person", handle)
        payload: dict[str, Any] | None = None
        if person is not None:
            event = self._person_event(person, "Death")
            if event is not None:
                date = event.get("date")
                if isinstance(date, dict):
                    year = date.get("year")
                    dateval = date.get("dateval")
                    if isinstance(dateval, list) and len(dateval) >= 3:
                        payload = {
                            "death": (
                                f"{int(dateval[2]):04d}-"
                                f"{int(dateval[1]):02d}-"
                                f"{int(dateval[0]):02d}"
                            )
                        }
                    elif isinstance(year, int):
                        payload = {"death": f"{year:04d}-01-01"}
        self._death_cache[handle] = payload
        return payload

    def _query_records(self, object_type: str, body: dict[str, Any]) -> dict[str, Any]:
        select = body.get("select")
        if not isinstance(select, list) or not select:
            select = ["handle", "gramps_id"]
        records = list(self.store.iter_type(object_type))
        where = body.get("where_expr")
        raw_env = body.get("env")
        env: dict[str, Any] = raw_env if isinstance(raw_env, dict) else {}
        if isinstance(where, str) and where:
            records = self._apply_where(records, where, env)
        total = len(records)
        try:
            after = int(str(body.get("after") or "0"))
        except ValueError:
            after = 0
        try:
            limit = int(body.get("limit") or 1000)
        except (TypeError, ValueError):
            limit = 1000
        limit = max(1, limit)
        page = records[after : after + limit]
        items = [self._project_query(object_type, record, select) for record in page]
        next_after = after + len(page)
        return {
            "items": items,
            "total": total,
            "next_after": str(next_after) if next_after < total else None,
        }

    def _apply_where(
        self,
        records: list[dict[str, Any]],
        where: str,
        env: dict[str, Any],
    ) -> list[dict[str, Any]]:
        import re

        match = re.fullmatch(
            r"\s*([A-Za-z0-9_.]+)\s*==\s*Env\.([A-Za-z0-9_]+)\s*", where
        )
        if not match:
            return records
        field, variable = match.groups()
        expected = env.get(variable)
        if not isinstance(expected, str):
            return records
        expected_lower = expected.casefold()
        filtered = []
        for record in records:
            value = self._select_value("person", record, field)
            if isinstance(value, str) and value.casefold() == expected_lower:
                filtered.append(record)
        return filtered

    def _project_query(
        self,
        object_type: str,
        record: dict[str, Any],
        select: Sequence[str],
    ) -> dict[str, Any]:
        item: dict[str, Any] = {}
        for expression in select:
            if not isinstance(expression, str):
                continue
            if " as " in expression:
                source, alias = expression.split(" as ", 1)
                item[alias.strip()] = self._select_value(
                    object_type, record, source.strip()
                )
            else:
                item[expression] = self._select_value(object_type, record, expression)
        return item

    def _select_value(
        self, object_type: str, record: dict[str, Any], expression: str
    ) -> Any:
        if expression in {"handle", "gramps_id"}:
            return record.get(expression)
        if expression in {"primary_name.first_name", "given_name"}:
            primary = record.get("primary_name")
            return primary.get("first_name") if isinstance(primary, dict) else None
        if expression == "surname":
            return self._select_value(
                object_type,
                record,
                "primary_name.surname_list[0].surname",
            )
        if expression == "primary_name.surname_list[0].surname":
            primary = record.get("primary_name")
            surnames = (
                primary.get("surname_list") if isinstance(primary, dict) else None
            )
            if isinstance(surnames, list) and surnames:
                first = surnames[0]
                return first.get("surname") if isinstance(first, dict) else None
            return None
        if expression in {"birth.date", "death.date"}:
            event = self._person_event(
                record, "Birth" if expression == "birth.date" else "Death"
            )
            if event is None:
                return None
            date = event.get("date")
            if isinstance(date, dict):
                return {"year": date.get("year")}
            return None
        if expression == "birth.place.title":
            event = self._person_event(record, "Birth")
            if event is None:
                return None
            place = self.store.get("place", str(event.get("place") or ""))
            if place is None:
                return None
            return place.get("title")
        if expression == "father.surname":
            father = self.store.get("person", str(record.get("father_handle") or ""))
            return (
                self._select_value(
                    "person", father, "primary_name.surname_list[0].surname"
                )
                if father
                else None
            )
        if expression == "mother.surname":
            mother = self.store.get("person", str(record.get("mother_handle") or ""))
            return (
                self._select_value(
                    "person", mother, "primary_name.surname_list[0].surname"
                )
                if mother
                else None
            )
        if expression == "name.value":
            name = record.get("name")
            return name.get("value") if isinstance(name, dict) else None
        return record.get(expression)

    def _search(self, params: dict[str, str]) -> tuple[list[dict[str, Any]], int]:
        query = (params.get("query") or "").strip().casefold()
        raw_types = params.get("type") or "person"
        types = [item for item in raw_types.split(",") if item]
        results: list[dict[str, Any]] = []
        for object_type in types:
            if object_type not in OBJECT_TYPES:
                continue
            for record in self.store.iter_type(object_type):
                title = self._search_title(object_type, record)
                if query and query not in title.casefold():
                    continue
                results.append(
                    {
                        "object_type": object_type,
                        "handle": record.get("handle"),
                        "gramps_id": record.get("gramps_id"),
                        "score": 1.0,
                        "object": record,
                    }
                )
        return results, len(results)

    @staticmethod
    def _search_title(object_type: str, record: dict[str, Any]) -> str:
        if object_type == "person":
            primary = record.get("primary_name")
            if isinstance(primary, dict):
                surnames = primary.get("surname_list") or []
                surname = ""
                if surnames and isinstance(surnames[0], dict):
                    surname = str(surnames[0].get("surname") or "")
                return f"{primary.get('first_name') or ''} {surname}".strip()
        for key in ("title", "name", "desc"):
            value = record.get(key)
            if isinstance(value, str):
                return value
            if isinstance(value, dict) and isinstance(value.get("value"), str):
                return str(value["value"])
        return str(record.get("gramps_id") or record.get("handle") or "")

    def _transactions(self, params: dict[str, str]) -> tuple[list[dict[str, Any]], int]:
        try:
            after_id = int(params.get("after_id", "0"))
        except ValueError:
            after_id = 0
        include_old = params.get("old", "false").lower() == "true"
        include_new = params.get("new", "false").lower() == "true"
        total_transactions = 100
        transactions: list[dict[str, Any]] = []
        people = self.store.handles("person")
        notes = self.store.handles("note")
        for index in range(1, total_transactions + 1):
            if index <= after_id:
                continue
            changes: list[dict[str, Any]] = []
            if index % 10 == 0 and notes:
                note = self.store.get("note", notes[(index // 10) % len(notes)])
                if note is not None:
                    change: dict[str, Any] = {
                        "_class": "Note",
                        "handle": note["handle"],
                        "trans_type": 1,
                    }
                    if include_old:
                        change["old"] = note
                    if include_new:
                        if index % 20 == 0:
                            # Omit the body so monitoring exercises its
                            # bounded NoteLookup path.
                            change["new"] = {
                                "_class": "Note",
                                "handle": note["handle"],
                                "gramps_id": note.get("gramps_id"),
                            }
                        else:
                            change["new"] = note
                    changes.append(change)
            elif people:
                person = self.store.get("person", people[(index * 7) % len(people)])
                if person is not None:
                    change = {
                        "_class": "Person",
                        "handle": person["handle"],
                        "trans_type": 1,
                    }
                    if include_old:
                        change["old"] = person
                    if include_new:
                        change["new"] = person
                    changes.append(change)
            transactions.append(
                {
                    "id": index,
                    "timestamp": 1704067200 + index,
                    "user": "benchmark",
                    "changes": changes,
                }
            )
        return transactions, len(transactions)

    def _embedding_vector(self, text: str) -> list[float]:
        dimensions = int(self.tree.spec.embedding_dimensions or 0)
        if dimensions <= 0:
            raise ValueError(
                "embedding_dimensions must be positive to generate vectors"
            )
        digest = hashlib.shake_256(
            f"{self.tree.spec.seed}:embedding:{text}".encode("utf-8")
        ).digest(dimensions * 2)
        vector = []
        for index in range(dimensions):
            raw = int.from_bytes(
                digest[index * 2 : index * 2 + 2], "little", signed=True
            )
            vector.append(raw / 32768.0)
        if not any(vector):
            vector[0] = 1.0
        return vector

    def _dispatch(self, request: Any) -> Any:
        import httpx

        method = request.method.upper()
        path = request.url.path
        params = dict(request.url.params)

        if path == "/api/token/" and method == "POST":
            return self._json_response(
                {"access_token": "benchmark", "refresh_token": "benchmark"}
            )
        if path in {"/api/trees/-", "/api/trees/"} and method == "GET":
            return self._json_response({"uuid": "tree-bench", "name": "Benchmark Tree"})
        if path == "/api/tasks/" and method == "GET":
            return self._json_response([], total=0)
        if path.startswith("/api/tasks/") and method == "GET":
            return self._json_response(
                {"id": path.rsplit("/", 1)[-1], "status": "done"}
            )
        if path == "/api/transactions/history/" and method == "GET":
            items, total = self._transactions(params)
            page, pagesize = self._page_params(params, total)
            if pagesize:
                start = (page - 1) * pagesize
                items = items[start : start + pagesize]
            return self._json_response(items, total=total)
        if path == "/api/search/" and method == "GET":
            items, total = self._search(params)
            page, pagesize = self._page_params(params, total)
            if pagesize:
                start = (page - 1) * pagesize
                items = items[start : start + pagesize]
            return self._json_response(items, total=total)
        if path == "/embeddings" and method == "POST":
            if int(self.tree.spec.embedding_dimensions or 0) <= 0:
                return self._json_response(
                    {"error": "embeddings are not configured for this tree"},
                    status=400,
                )
            body = json.loads(request.content or b"{}")
            inputs = body.get("input") if isinstance(body, dict) else None
            if not isinstance(inputs, list):
                return self._json_response({"error": "input required"}, status=400)
            self.embedding_requests += 1
            data = [
                {"index": index, "embedding": self._embedding_vector(str(text))}
                for index, text in enumerate(inputs)
            ]
            return self._json_response({"data": data, "model": "benchmark"})

        if path.startswith("/api/living/") and method == "GET":
            suffix = path[len("/api/living/") :]
            if suffix.endswith("/dates"):
                handle = unquote(suffix[: -len("/dates")])
                if self.store.get("person", handle) is None:
                    return self._json_response({"error": "not found"}, status=404)
                payload = self._death_payload(handle)
                return self._json_response(payload or {})
            handle = unquote(suffix)
            if self.store.get("person", handle) is None:
                return self._json_response({"error": "not found"}, status=404)
            return self._json_response({"living": self._living(handle)})

        if path.startswith("/api/"):
            parts = [part for part in path.split("/") if part]
            if len(parts) >= 2:
                collection = parts[1]
                object_type = COLLECTION_TYPES.get(collection)
                if object_type is not None:
                    if len(parts) == 2 and method == "GET":
                        items, total = self._list_records(object_type, params)
                        page, pagesize = self._page_params(params, total)
                        if pagesize:
                            start = (page - 1) * pagesize
                            items = items[start : start + pagesize]
                        keys = params.get("keys")
                        if keys:
                            items = [self._project(item, keys) for item in items]
                        return self._json_response(items, total=total)
                    if len(parts) == 3 and parts[2] == "query" and method == "POST":
                        body = json.loads(request.content or b"{}")
                        return self._json_response(
                            self._query_records(object_type, body)
                        )
                    if len(parts) == 3 and method == "GET":
                        handle = unquote(parts[2])
                        record = self.store.get(object_type, handle)
                        if record is None:
                            return self._json_response(
                                {"error": "not found"}, status=404
                            )
                        etag = f'"{object_type}-{handle}"'
                        if request.headers.get("If-None-Match") == etag:
                            return httpx.Response(304, headers={"ETag": etag})
                        keys = params.get("keys")
                        if keys:
                            record = self._project(record, keys)
                        return self._json_response(record, etag=etag)
        return self._json_response({"error": "not found", "path": path}, status=404)


__all__ = [
    "DEFAULT_SEED",
    "GENERATOR_NAME",
    "GENERATOR_VERSION",
    "OBJECT_TYPES",
    "PROFILE_DEFAULTS",
    "RecordStore",
    "SyntheticApi",
    "SyntheticTree",
    "TreeSpec",
    "generate",
    "planned_counts",
]

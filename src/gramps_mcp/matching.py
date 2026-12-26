"""Identity resolution and fuzzy matching for tree snapshots.

Matching is deliberately conservative.  Deterministic identifiers win
first; fuzzy person matches must clear score, margin, and strong-feature
requirements before they are accepted automatically.  Everything else is
returned as review-required candidates rather than silently merged.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, cast

from .evidence import _dates_compatible, _norm
from .media import checksum_hex, checksum_matches
from .merge import _values_equal
from .quality import DEFAULT_DUPLICATE_THRESHOLDS, _similarity
from .tree_model import CanonicalRecord, TreeSnapshot, type_string

PERSON_WEIGHTS = {
    "surname": 0.25,
    "given": 0.25,
    "birth": 0.20,
    "death": 0.08,
    "birth_place": 0.08,
    "gender": 0.04,
    "family_context": 0.10,
}


@dataclass(frozen=True, slots=True)
class MatchOptions:
    """Thresholds and bounds for matching."""

    fuzzy_threshold: float = 0.82
    auto_match_threshold: float = 0.93
    match_margin: float = 0.05
    max_candidates: int = 10
    deletion_min_match_ratio: float = 0.8
    allow_fuzzy: bool = True
    person_weights: dict[str, float] | None = None

    @classmethod
    def from_value(cls, value: "MatchOptions | dict[str, Any] | None") -> "MatchOptions":
        if value is None:
            return cls()
        if isinstance(value, cls):
            return value
        data = dict(cast(dict[str, Any], value))
        return cls(**{key: data[key] for key in data if key in cls.__dataclass_fields__})


def _active_person_weights(
    weights: "dict[str, float] | None",
) -> dict[str, float]:
    """Return learned weights only when the learning flag is enabled."""

    if not weights:
        return PERSON_WEIGHTS
    from .ai_provider import learning_enabled

    if not learning_enabled():
        return PERSON_WEIGHTS
    cleaned = {
        name: max(0.0, float(weights.get(name, 0.0)))
        for name in PERSON_WEIGHTS
    }
    total = sum(cleaned.values())
    if total <= 0:
        return PERSON_WEIGHTS
    return {name: value / total for name, value in cleaned.items()}


def learned_person_weights(ctx: Any) -> dict[str, float] | None:
    """Load the current user's learned person weights when enabled."""

    from .ai_provider import learning_enabled

    if not learning_enabled():
        return None
    try:
        from .feedback_store import load_active_model

        model = load_active_model(ctx)
    except Exception:
        return None
    return dict(model.person_weights) if model is not None else None


@dataclass(frozen=True, slots=True)
class MatchCandidate:
    """One possible current-tree match for an incoming record."""

    incoming_key: str
    current_key: str
    score: float
    method: str
    features: dict[str, float] = field(default_factory=dict)
    handle: str | None = None
    gramps_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "incoming_key": self.incoming_key,
            "current_key": self.current_key,
            "score": self.score,
            "method": self.method,
            "features": dict(self.features),
            "handle": self.handle,
            "gramps_id": self.gramps_id,
        }


@dataclass(slots=True)
class MatchInfo:
    """The chosen match (or review-required candidates) for one record."""

    incoming_key: str
    current_key: str | None = None
    method: str = "none"
    score: float = 0.0
    confidence: str = "none"
    features: dict[str, float] = field(default_factory=dict)
    candidates: list[MatchCandidate] = field(default_factory=list)
    conflict: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "incoming_key": self.incoming_key,
            "current_key": self.current_key,
            "method": self.method,
            "score": self.score,
            "confidence": self.confidence,
            "features": dict(self.features),
            "candidates": [candidate.to_dict() for candidate in self.candidates],
            "conflict": self.conflict,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "MatchInfo":
        return cls(
            incoming_key=str(payload.get("incoming_key") or ""),
            current_key=payload.get("current_key"),
            method=str(payload.get("method") or "none"),
            score=float(payload.get("score") or 0.0),
            confidence=str(payload.get("confidence") or "none"),
            features=dict(payload.get("features") or {}),
            candidates=[
                MatchCandidate(
                    incoming_key=str(item.get("incoming_key") or ""),
                    current_key=str(item.get("current_key") or ""),
                    score=float(item.get("score") or 0.0),
                    method=str(item.get("method") or ""),
                    features=dict(item.get("features") or {}),
                    handle=item.get("handle"),
                    gramps_id=item.get("gramps_id"),
                )
                for item in payload.get("candidates") or []
            ],
            conflict=payload.get("conflict"),
        )


@dataclass(slots=True)
class MatchPlan:
    """Result of matching an incoming snapshot against a current snapshot."""

    matches: dict[str, MatchInfo] = field(default_factory=dict)
    unmatched_incoming: list[str] = field(default_factory=list)
    unmatched_current: list[str] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "matches": {
                key: info.to_dict() for key, info in self.matches.items()
            },
            "unmatched_incoming": list(self.unmatched_incoming),
            "unmatched_current": list(self.unmatched_current),
            "conflicts": list(self.conflicts),
            "stats": dict(self.stats),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "MatchPlan":
        return cls(
            matches={
                str(key): MatchInfo.from_dict(value)
                for key, value in (payload.get("matches") or {}).items()
            },
            unmatched_incoming=[
                str(item) for item in payload.get("unmatched_incoming") or []
            ],
            unmatched_current=[
                str(item) for item in payload.get("unmatched_current") or []
            ],
            conflicts=list(payload.get("conflicts") or []),
            stats=dict(payload.get("stats") or {}),
        )


# ---------------------------------------------------------------------------
# Record feature helpers


def _name_entries(record: CanonicalRecord) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    names = []
    primary = record.data.get("primary_name")
    if isinstance(primary, dict):
        names.append(primary)
    for name in record.data.get("alternate_names") or []:
        if isinstance(name, dict):
            names.append(name)
    for name in names:
        given = str(name.get("first_name") or "")
        surnames = " ".join(
            str(item.get("surname") or "")
            for item in name.get("surname_list") or []
            if isinstance(item, dict)
        )
        if given or surnames:
            entries.append((given, surnames))
    return entries


def _full_name(record: CanonicalRecord) -> str:
    given, surname = (_name_entries(record) or [("", "")])[0]
    return _norm(f"{given} {surname}")


def _best_name_similarity(
    left: CanonicalRecord,
    right: CanonicalRecord,
    index: int,
) -> float | None:
    left_entries = _name_entries(left)
    right_entries = _name_entries(right)
    if not left_entries or not right_entries:
        return None
    best = 0.0
    comparable = False
    for left_name in left_entries:
        for right_name in right_entries:
            left_value = _norm(left_name[index])
            right_value = _norm(right_name[index])
            if not left_value or not right_value:
                continue
            comparable = True
            best = max(best, _similarity(left_value, right_value))
    return best if comparable else None


def _date_similarity(
    left: dict[str, Any] | None,
    right: dict[str, Any] | None,
) -> float | None:
    if not left or not right:
        return None
    if _values_equal(left, right) or (
        _date_identity(left) is not None
        and _date_identity(left) == _date_identity(right)
    ):
        return 1.0
    left_year = _date_year(left)
    right_year = _date_year(right)
    if left_year is not None and right_year is not None and left_year == right_year:
        return 0.8
    compatible = _dates_compatible(left, right, 0)
    if compatible is True:
        return 0.6
    if compatible is False:
        return 0.0
    return None


def _date_identity(value: dict[str, Any]) -> tuple[Any, ...] | None:
    """Exact date identity without derived ``sortval``/``year``/``text``.

    Gramps reads add derived fields that GEDCOM-parsed dates do not carry,
    so whole-dict equality would downgrade identical dates to "same year".
    Empty dates have no identity.
    """

    dateval = value.get("dateval")
    if not isinstance(dateval, list) or not any(
        part for part in dateval[:3] if isinstance(part, int)
    ):
        return None
    return (
        int(value.get("calendar") or 0),
        int(value.get("modifier") or 0),
        int(value.get("quality") or 0),
        tuple(dateval),
    )


def _date_year(value: dict[str, Any]) -> int | None:
    dateval = value.get("dateval")
    if isinstance(dateval, list) and len(dateval) >= 3:
        year = dateval[2]
        if isinstance(year, int) and year > 0:
            return year
    return None


def _gender(record: CanonicalRecord) -> int | None:
    value = record.data.get("gender")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _birth_place(record: CanonicalRecord) -> str:
    birth = record.facts.get("birth")
    if isinstance(birth, dict):
        return str(birth.get("place") or "")
    return ""


def _context_names(snapshot: TreeSnapshot, record: CanonicalRecord) -> set[str]:
    names: set[str] = set()
    family_keys = [
        *record.refs.get("family_list", []),
        *record.refs.get("parent_family_list", []),
    ]
    for family_key in family_keys:
        family = snapshot.records.get(family_key)
        if family is None:
            continue
        for field_name in ("father_handle", "mother_handle", "child_ref_list"):
            for person_key in family.refs.get(field_name, []):
                if person_key == record.key:
                    continue
                person = snapshot.records.get(person_key)
                if person is not None:
                    name = _full_name(person)
                    if name:
                        names.add(name)
    return names


def _context_similarity(
    left: set[str], right: set[str]
) -> float | None:
    if not left or not right:
        return None
    union = left | right
    return len(left & right) / len(union) if union else None


def score_person(
    incoming: CanonicalRecord,
    current: CanonicalRecord,
    *,
    weights: dict[str, float] | None = None,
) -> tuple[float, dict[str, float]]:
    """Score a person pair using the documented weighted feature model.

    ``weights`` is only honored when ``GRAMPS_MCP_LEARNING`` is enabled; the
    deterministic default is unchanged otherwise.
    """

    features: dict[str, float] = {}
    surname = _best_name_similarity(incoming, current, 1)
    if surname is not None:
        features["surname"] = round(surname, 4)
    given = _best_name_similarity(incoming, current, 0)
    if given is not None:
        features["given"] = round(given, 4)
    birth = _date_similarity(
        incoming.facts.get("birth", {}).get("date")
        if isinstance(incoming.facts.get("birth"), dict)
        else None,
        current.facts.get("birth", {}).get("date")
        if isinstance(current.facts.get("birth"), dict)
        else None,
    )
    if birth is not None:
        features["birth"] = round(birth, 4)
    death = _date_similarity(
        incoming.facts.get("death", {}).get("date")
        if isinstance(incoming.facts.get("death"), dict)
        else None,
        current.facts.get("death", {}).get("date")
        if isinstance(current.facts.get("death"), dict)
        else None,
    )
    if death is not None:
        features["death"] = round(death, 4)
    left_place = _birth_place(incoming)
    right_place = _birth_place(current)
    if left_place and right_place:
        features["birth_place"] = round(
            _similarity(_norm(left_place), _norm(right_place)), 4
        )
    left_gender = _gender(incoming)
    right_gender = _gender(current)
    if (
        left_gender is not None
        and right_gender is not None
        and left_gender != 2
        and right_gender != 2
    ):
        features["gender"] = 1.0 if left_gender == right_gender else 0.0
    left_context = set(incoming.facts.get("family_context") or ())
    right_context = set(current.facts.get("family_context") or ())
    context = _context_similarity(left_context, right_context)
    if context is not None:
        features["family_context"] = round(context, 4)

    total_weight = 0.0
    weighted = 0.0
    active_weights = _active_person_weights(weights)
    for name, weight in active_weights.items():
        if name in features:
            total_weight += weight
            weighted += weight * features[name]
    score = weighted / total_weight if total_weight else 0.0
    return round(score, 4), features


def _has_strong_feature(features: dict[str, float]) -> bool:
    return any(
        name in features and features[name] > 0
        for name in ("birth", "death", "family_context")
    )


def media_identity_keys(record: CanonicalRecord) -> list[tuple[str, ...]]:
    """Return exact identity keys for a media record.

    Checksums are normalized so ``ABC123`` and ``md5:abc123`` compare equal.
    Paths are only a fallback when no checksum is present.
    """

    if record.object_type != "media":
        return []
    checksum = checksum_hex(record.data.get("checksum"))
    if checksum:
        return [("checksum", checksum)]
    return [("path", _norm(str(record.data.get("path") or "")))]


def _exact_key(record: CanonicalRecord) -> tuple[str, ...] | None:
    if record.object_type == "source":
        return (
            _norm(str(record.data.get("title") or "")),
            _norm(str(record.data.get("author") or "")),
        )
    if record.object_type == "repository":
        return (_norm(str(record.data.get("name") or "")),)
    if record.object_type == "note":
        text = record.data.get("text")
        if isinstance(text, dict):
            text = text.get("string")
        return (_norm(str(text or "")),)
    if record.object_type == "media":
        keys = media_identity_keys(record)
        return keys[0] if keys else None
    if record.object_type == "place":
        name = record.data.get("name")
        if isinstance(name, dict):
            name = name.get("value")
        return (
            _norm(str(name or record.data.get("title") or "")),
            str(record.data.get("lat") or ""),
            str(record.data.get("long") or ""),
        )
    return None


def _exact_keys(
    record: CanonicalRecord, *, for_index: bool = False
) -> list[tuple[str, ...]]:
    """Return exact lookup keys, including partial keys for sparse records.

    ``for_index`` adds fallback keys for the current tree.  Incoming records
    only use the fallback when their own value is missing, so a record with a
    different author/coordinate set is never exact-matched on name alone.
    """

    if record.object_type == "place":
        name = record.data.get("name")
        if isinstance(name, dict):
            name = name.get("value")
        normalized = _norm(str(name or record.data.get("title") or ""))
        lat = str(record.data.get("lat") or "")
        long = str(record.data.get("long") or "")
        if lat and long:
            keys: list[tuple[str, ...]] = [(normalized, lat, long)]
            if for_index:
                keys.append((normalized,))
            return keys
        return [(normalized,)]
    if record.object_type == "source":
        title = _norm(str(record.data.get("title") or ""))
        author = _norm(str(record.data.get("author") or ""))
        if author:
            keys = [(title, author)]
            if for_index:
                keys.append((title,))
            return keys
        return [(title,)]
    exact = _exact_key(record)
    return [exact] if exact is not None else []


def build_candidate_index(current: TreeSnapshot) -> dict[str, Any]:
    """Build lookup tables used by the matching passes."""

    index: dict[str, Any] = {
        "by_gramps_id": {},
        "by_handle": {},
        "by_identifier": {},
        "by_type": {},
        "exact": {},
    }
    for key, record in current.records.items():
        index["by_type"].setdefault(record.object_type, []).append(key)
        if record.gramps_id:
            index["by_gramps_id"].setdefault(record.gramps_id, []).append(key)
        if record.handle:
            index["by_handle"][record.handle] = key
        for values in record.identifiers.values().values():
            for value in values:
                index["by_identifier"].setdefault(value, []).append(key)
        for exact in _exact_keys(record, for_index=True):
            index["exact"].setdefault(record.object_type, {}).setdefault(
                exact, []
            ).append(key)
    for keys in index["by_type"].values():
        keys.sort()
    return index


def _candidate(
    incoming: CanonicalRecord,
    current: CanonicalRecord,
    score: float,
    method: str,
    features: dict[str, float] | None = None,
) -> MatchCandidate:
    return MatchCandidate(
        incoming_key=incoming.key,
        current_key=current.key,
        score=round(score, 4),
        method=method,
        features=features or {},
        handle=current.handle,
        gramps_id=current.gramps_id,
    )


def _sanity_conflict(
    incoming: CanonicalRecord,
    current: CanonicalRecord,
) -> bool:
    """Return True when deterministic IDs point at obviously different people."""

    if incoming.object_type != "person":
        return False
    incoming_names = _name_entries(incoming)
    current_names = _name_entries(current)
    if not incoming_names or not current_names:
        return False
    name_score = _best_name_similarity(incoming, current, 0)
    surname_score = _best_name_similarity(incoming, current, 1)
    # A strong name conflict is sufficient: a reused Gramps ID must not
    # silently attach a completely different person just because one or both
    # records lack dates.
    return (
        name_score is not None
        and surname_score is not None
        and name_score < 0.3
        and surname_score < 0.3
    )


def assign_one_to_one(
    candidates: Iterable[MatchCandidate],
    *,
    options: MatchOptions | None = None,
) -> tuple[dict[str, MatchCandidate], list[dict[str, Any]]]:
    """Stable greedy one-to-one assignment.

    Returns ``(assignments, conflicts)``.  A candidate whose current record
    was claimed by a higher-scoring incoming record produces a
    ``duplicate_identity`` conflict.
    """

    options = options or MatchOptions()
    by_incoming: dict[str, list[MatchCandidate]] = {}
    for candidate in candidates:
        by_incoming.setdefault(candidate.incoming_key, []).append(candidate)
    for values in by_incoming.values():
        values.sort(key=lambda item: (-item.score, item.current_key))
    ordered = sorted(
        (candidate for values in by_incoming.values() for candidate in values),
        key=lambda item: (-item.score, item.incoming_key, item.current_key),
    )
    assignments: dict[str, MatchCandidate] = {}
    used_current: dict[str, str] = {}
    for candidate in ordered:
        if candidate.incoming_key in assignments:
            continue
        if candidate.current_key in used_current:
            continue
        assignments[candidate.incoming_key] = candidate
        used_current[candidate.current_key] = candidate.incoming_key
    conflicts: list[dict[str, Any]] = []
    for incoming_key, values in sorted(by_incoming.items()):
        if incoming_key in assignments or not values:
            continue
        best = values[0]
        owner = used_current.get(best.current_key)
        if owner is not None:
            conflicts.append(
                {
                    "kind": "duplicate_identity",
                    "incoming_key": incoming_key,
                    "current_key": best.current_key,
                    "claimed_by": owner,
                    "message": (
                        "Two incoming records claim the same current record; "
                        "resolve the duplicate identity before applying."
                    ),
                }
            )
    return assignments, conflicts


def _family_score(
    incoming: CanonicalRecord,
    current: CanonicalRecord,
    matches: dict[str, MatchInfo],
) -> tuple[float, dict[str, float]]:
    features: dict[str, float] = {}
    score = 0.0
    weight = 0.0
    parent_matches = 0
    for field_name in ("father_handle", "mother_handle"):
        incoming_parents = incoming.refs.get(field_name) or []
        current_parents = current.refs.get(field_name) or []
        incoming_parent = incoming_parents[0] if incoming_parents else None
        current_parent = current_parents[0] if current_parents else None
        if incoming_parent and current_parent:
            info = matches.get(incoming_parent)
            if info is not None and info.current_key == current_parent:
                parent_matches += 1
    relationship_feature = False
    if parent_matches:
        features["parents"] = parent_matches / 2
        score += 0.55 * (parent_matches / 2)
        weight += 0.55
        relationship_feature = True
    incoming_children = set(incoming.refs.get("child_ref_list", []))
    current_children = set(current.refs.get("child_ref_list", []))
    mapped_children = {
        matches[child].current_key
        for child in incoming_children
        if child in matches and matches[child].current_key
    }
    if incoming_children and current_children:
        union = mapped_children | current_children
        overlap = len(mapped_children & current_children) / len(union) if union else 0.0
        features["children"] = round(overlap, 4)
        score += 0.30 * overlap
        weight += 0.30
        relationship_feature = True
    incoming_type = type_string(incoming.data.get("type"))
    current_type = type_string(current.data.get("type"))
    if incoming_type and current_type:
        type_score = _similarity(_norm(incoming_type), _norm(current_type))
        features["type"] = round(type_score, 4)
        score += 0.15 * type_score
        weight += 0.15
    if not relationship_feature:
        # Family type alone must never make two unrelated families match.
        return 0.0, features
    return (round(min(score / weight, 1.0), 4) if weight else 0.0), features


def _event_score(
    incoming: CanonicalRecord,
    current: CanonicalRecord,
) -> tuple[float, dict[str, float]]:
    features: dict[str, float] = {}
    score = 0.0
    weight = 0.0
    incoming_type = _norm(type_string(incoming.data.get("type")))
    current_type = _norm(type_string(current.data.get("type")))
    if incoming_type and current_type:
        type_score = _similarity(incoming_type, current_type)
        features["type"] = round(type_score, 4)
        score += 0.40 * type_score
        weight += 0.40
    date_score = _date_similarity(
        incoming.data.get("date") if isinstance(incoming.data.get("date"), dict) else None,
        current.data.get("date") if isinstance(current.data.get("date"), dict) else None,
    )
    if date_score is not None:
        features["date"] = round(date_score, 4)
        score += 0.30 * date_score
        weight += 0.30
    incoming_place = str(incoming.facts.get("place") or "")
    current_place = str(current.facts.get("place") or "")
    if incoming_place and current_place:
        place_score = _similarity(_norm(incoming_place), _norm(current_place))
        features["place"] = round(place_score, 4)
        score += 0.20 * place_score
        weight += 0.20
    incoming_desc = _norm(str(incoming.data.get("description") or ""))
    current_desc = _norm(str(current.data.get("description") or ""))
    if incoming_desc and current_desc:
        desc_score = _similarity(incoming_desc, current_desc)
        features["description"] = round(desc_score, 4)
        score += 0.10 * desc_score
        weight += 0.10
    return (round(min(score / weight, 1.0), 4) if weight else 0.0), features


def _citation_score(
    incoming: CanonicalRecord,
    current: CanonicalRecord,
    matches: dict[str, MatchInfo],
) -> tuple[float, dict[str, float]]:
    features: dict[str, float] = {}
    score = 0.0
    weight = 0.0
    incoming_sources = incoming.refs.get("source_handle") or []
    current_sources = current.refs.get("source_handle") or []
    incoming_source = incoming_sources[0] if incoming_sources else None
    current_source = current_sources[0] if current_sources else None
    if incoming_source and current_source:
        info = matches.get(incoming_source)
        source_match = info is not None and info.current_key == current_source
        features["source"] = 1.0 if source_match else 0.0
        score += 0.45 * features["source"]
        weight += 0.45
    incoming_page = _norm(str(incoming.data.get("page") or ""))
    current_page = _norm(str(current.data.get("page") or ""))
    if incoming_page and current_page:
        page_score = _similarity(incoming_page, current_page)
        features["page"] = round(page_score, 4)
        score += 0.35 * page_score
        weight += 0.35
    date_score = _date_similarity(
        incoming.data.get("date") if isinstance(incoming.data.get("date"), dict) else None,
        current.data.get("date") if isinstance(current.data.get("date"), dict) else None,
    )
    if date_score is not None:
        features["date"] = round(date_score, 4)
        score += 0.20 * date_score
        weight += 0.20
    return (round(min(score / weight, 1.0), 4) if weight else 0.0), features


def _generic_score(
    incoming: CanonicalRecord,
    current: CanonicalRecord,
) -> tuple[float, dict[str, float]]:
    features: dict[str, float] = {}
    if incoming.object_type == "source":
        title = _similarity(
            _norm(str(incoming.data.get("title") or "")),
            _norm(str(current.data.get("title") or "")),
        )
        left_author = _norm(str(incoming.data.get("author") or ""))
        right_author = _norm(str(current.data.get("author") or ""))
        features = {"title": round(title, 4)}
        if left_author and right_author:
            author = _similarity(left_author, right_author)
            features["author"] = round(author, 4)
            return round(0.75 * title + 0.25 * author, 4), features
        return round(title, 4), features
    if incoming.object_type == "repository":
        name = _similarity(
            _norm(str(incoming.data.get("name") or "")),
            _norm(str(current.data.get("name") or "")),
        )
        return round(name, 4), {"name": round(name, 4)}
    if incoming.object_type == "note":
        left = incoming.data.get("text")
        right = current.data.get("text")
        left = left.get("string") if isinstance(left, dict) else left
        right = right.get("string") if isinstance(right, dict) else right
        score = _similarity(_norm(str(left or "")), _norm(str(right or "")))
        return round(score, 4), {"text": round(score, 4)}
    if incoming.object_type == "media":
        checksum_match = checksum_matches(
            incoming.data.get("checksum"), current.data.get("checksum")
        )
        path = _similarity(
            _norm(str(incoming.data.get("path") or "")),
            _norm(str(current.data.get("path") or "")),
        )
        score = 1.0 if checksum_match else path
        return round(score, 4), {
            "checksum": 1.0 if checksum_match else 0.0,
            "path": round(path, 4),
        }
    if incoming.object_type == "place":
        left_name = incoming.data.get("name")
        right_name = current.data.get("name")
        left_name = left_name.get("value") if isinstance(left_name, dict) else left_name
        right_name = (
            right_name.get("value") if isinstance(right_name, dict) else right_name
        )
        name = _similarity(_norm(str(left_name or "")), _norm(str(right_name or "")))
        features = {"name": round(name, 4)}
        if (
            incoming.data.get("lat")
            and incoming.data.get("long")
            and current.data.get("lat")
            and current.data.get("long")
        ):
            coords = 1.0 if (
                incoming.data.get("lat") == current.data.get("lat")
                and incoming.data.get("long") == current.data.get("long")
            ) else 0.0
            features["coordinates"] = coords
            return round(0.8 * name + 0.2 * coords, 4), features
        return round(name, 4), features
    return 0.0, features


def match_records(
    incoming: TreeSnapshot,
    current: TreeSnapshot,
    *,
    options: MatchOptions | dict[str, Any] | None = None,
    weights: dict[str, float] | None = None,
) -> MatchPlan:
    """Match an incoming snapshot against the current tree."""

    options = MatchOptions.from_value(options)
    active_weights = _active_person_weights(weights or options.person_weights)
    learned_applied = active_weights is not PERSON_WEIGHTS
    index = build_candidate_index(current)
    matches: dict[str, MatchInfo] = {}
    conflicts: list[dict[str, Any]] = []
    used_current: set[str] = set()

    # Family context is derived once per person for the fuzzy passes.
    incoming_context = {
        key: _context_names(incoming, record)
        for key, record in incoming.records.items()
        if record.object_type == "person"
    }
    current_context = {
        key: _context_names(current, record)
        for key, record in current.records.items()
        if record.object_type == "person"
    }
    for key, names in incoming_context.items():
        incoming.records[key].facts.setdefault("family_context", sorted(names))
    for key, names in current_context.items():
        current.records[key].facts.setdefault("family_context", sorted(names))

    def record_match(
        incoming_record: CanonicalRecord,
        current_record: CanonicalRecord,
        *,
        method: str,
        score: float,
        confidence: str,
        features: dict[str, float] | None = None,
        candidates: list[MatchCandidate] | None = None,
        conflict: str | None = None,
    ) -> None:
        if incoming_record.object_type != current_record.object_type:
            return
        info = MatchInfo(
            incoming_key=incoming_record.key,
            current_key=current_record.key,
            method=method,
            score=score,
            confidence=confidence,
            features=features or {},
            candidates=candidates or [],
            conflict=conflict,
        )
        matches[incoming_record.key] = info
        used_current.add(current_record.key)
        if conflict:
            conflicts.append(
                {
                    "kind": conflict,
                    "incoming_key": incoming_record.key,
                    "current_key": current_record.key,
                    "message": (
                        "Deterministic identifiers point to records with "
                        "very different names and dates; verify identity."
                        if conflict == "identity"
                        else "Identity requires review."
                    ),
                }
            )

    # 1. Exact Gramps ID.
    for key in sorted(incoming.records):
        record = incoming.records[key]
        if key in matches or not record.gramps_id:
            continue
        candidates = [
            candidate
            for candidate in index["by_gramps_id"].get(record.gramps_id, [])
            if current.records[candidate].object_type == record.object_type
        ]
        if not candidates:
            continue
        current_record = current.records[sorted(candidates)[0]]
        conflict = "identity" if _sanity_conflict(record, current_record) else None
        record_match(
            record,
            current_record,
            method="gramps_id",
            score=1.0,
            confidence="review" if conflict else "exact",
            conflict=conflict,
        )

    # 2. REFN/RIN/UID/AFN/RFN and XREF-as-ID.
    for key in sorted(incoming.records):
        record = incoming.records[key]
        if key in matches:
            continue
        found: list[tuple[str, str]] = []
        for kind, values in record.identifiers.values().items():
            for value in values:
                for current_key in index["by_identifier"].get(value, []):
                    if (
                        current.records[current_key].object_type
                        == record.object_type
                    ):
                        found.append((kind, current_key))
        xref_values = [record.xref] if record.xref else []
        for value in xref_values:
            if value in index["by_gramps_id"]:
                found.extend(
                    ("xref", item)
                    for item in index["by_gramps_id"][value]
                    if current.records[item].object_type == record.object_type
                )
            if value in index["by_handle"]:
                current_key = index["by_handle"][value]
                if (
                    current.records[current_key].object_type
                    == record.object_type
                ):
                    found.append(("xref", current_key))
        if not found:
            continue
        found.sort(key=lambda item: (item[0], item[1]))
        method, current_key = found[0]
        current_record = current.records[current_key]
        conflict = "identity" if _sanity_conflict(record, current_record) else None
        record_match(
            record,
            current_record,
            method=method,
            score=1.0,
            confidence="review" if conflict else "exact",
            conflict=conflict,
        )

    # 3. Exact non-person keys.
    for key in sorted(incoming.records):
        record = incoming.records[key]
        if key in matches or record.object_type == "person":
            continue
        candidates = []
        all_candidates: list[str] = []
        for exact in _exact_keys(record):
            all_candidates = index["exact"].get(record.object_type, {}).get(exact, [])
            candidates = [item for item in all_candidates if item not in used_current]
            if candidates:
                break
        if not candidates:
            if all_candidates:
                claimed = sorted(all_candidates)[0]
                claimed_record = current.records[claimed]
                matches[key] = MatchInfo(
                    incoming_key=key,
                    current_key=None,
                    method=f"exact_{record.object_type}",
                    score=1.0,
                    confidence="review",
                    candidates=[
                        _candidate(
                            record,
                            claimed_record,
                            1.0,
                            f"exact_{record.object_type}",
                        )
                    ],
                    conflict="duplicate_identity",
                )
                conflicts.append(
                    {
                        "kind": "duplicate_identity",
                        "incoming_key": key,
                        "current_key": claimed,
                        "claimed_by": used_current and next(
                            (
                                info_key
                                for info_key, info in matches.items()
                                if info.current_key == claimed
                            ),
                            None,
                        ),
                        "message": (
                            "Two incoming records claim the same current record; "
                            "resolve the duplicate identity before applying."
                        ),
                    }
                )
            continue
        current_record = current.records[sorted(candidates)[0]]
        record_match(
            record,
            current_record,
            method=f"exact_{record.object_type}",
            score=1.0,
            confidence="exact",
        )

    # 4. Fuzzy person matching with one-to-one assignment.
    if options.allow_fuzzy:
        person_candidates: list[MatchCandidate] = []
        for key in sorted(incoming.records):
            record = incoming.records[key]
            if key in matches or record.object_type != "person":
                continue
            scored: list[MatchCandidate] = []
            for current_key in index["by_type"].get("person", []):
                if current_key in used_current:
                    continue
                current_record = current.records[current_key]
                score, features = score_person(
                    record, current_record, weights=active_weights
                )
                if score >= options.fuzzy_threshold:
                    scored.append(
                        _candidate(
                            record,
                            current_record,
                            score,
                            "fuzzy_person",
                            features,
                        )
                    )
            scored.sort(key=lambda item: (-item.score, item.current_key))
            person_candidates.extend(scored[: options.max_candidates])
        assignments, duplicate_conflicts = assign_one_to_one(
            person_candidates, options=options
        )
        conflicts.extend(duplicate_conflicts)
        for duplicate in duplicate_conflicts:
            incoming_key = duplicate["incoming_key"]
            if incoming_key in matches:
                continue
            alternatives = sorted(
                (
                    item
                    for item in person_candidates
                    if item.incoming_key == incoming_key
                ),
                key=lambda item: (-item.score, item.current_key),
            )
            matches[incoming_key] = MatchInfo(
                incoming_key=incoming_key,
                current_key=None,
                method="fuzzy_person",
                score=alternatives[0].score if alternatives else 0.0,
                confidence="review",
                features=alternatives[0].features if alternatives else {},
                candidates=alternatives,
                conflict="duplicate_identity",
            )
        for incoming_key, candidate in sorted(assignments.items()):
            record = incoming.records[incoming_key]
            current_record = current.records[candidate.current_key]
            alternatives = sorted(
                (
                    item
                    for item in person_candidates
                    if item.incoming_key == incoming_key
                ),
                key=lambda item: (-item.score, item.current_key),
            )
            runner_up = next(
                (item.score for item in alternatives if item.current_key != candidate.current_key),
                0.0,
            )
            margin = candidate.score - runner_up
            strong = _has_strong_feature(candidate.features)
            if (
                candidate.score >= options.auto_match_threshold
                and margin >= options.match_margin
                and strong
            ):
                record_match(
                    record,
                    current_record,
                    method="fuzzy_person",
                    score=candidate.score,
                    confidence="auto",
                    features=candidate.features,
                    candidates=alternatives,
                )
            else:
                matches[incoming_key] = MatchInfo(
                    incoming_key=incoming_key,
                    current_key=None,
                    method="fuzzy_person",
                    score=candidate.score,
                    confidence="review",
                    features=candidate.features,
                    candidates=alternatives,
                    conflict="identity",
                )
                conflicts.append(
                    {
                        "kind": "identity",
                        "incoming_key": incoming_key,
                        "current_key": candidate.current_key,
                        "message": (
                            "Fuzzy person match requires review "
                            f"(score {candidate.score:.2f}, margin {margin:.2f})."
                        ),
                    }
                )

    # 5. Family matching from matched spouses/children.
    for key in sorted(incoming.records):
        record = incoming.records[key]
        if key in matches or record.object_type != "family":
            continue
        scored = []
        for current_key in index["by_type"].get("family", []):
            if current_key in used_current:
                continue
            current_record = current.records[current_key]
            score, features = _family_score(record, current_record, matches)
            if score >= options.fuzzy_threshold:
                scored.append(
                    _candidate(record, current_record, score, "family", features)
                )
        scored.sort(key=lambda item: (-item.score, item.current_key))
        if not scored:
            continue
        best = scored[0]
        runner_up = scored[1].score if len(scored) > 1 else 0.0
        has_relationship = (
            best.features.get("parents", 0) > 0
            or best.features.get("children", 0) > 0
        )
        if (
            has_relationship
            and best.score >= options.auto_match_threshold
            and best.score - runner_up >= options.match_margin
        ):
            record_match(
                record,
                current.records[best.current_key],
                method="family",
                score=best.score,
                confidence="auto",
                features=best.features,
                candidates=scored[: options.max_candidates],
            )
        else:
            matches[key] = MatchInfo(
                incoming_key=key,
                current_key=None,
                method="family",
                score=best.score,
                confidence="review",
                features=best.features,
                candidates=scored[: options.max_candidates],
                conflict="identity",
            )
            conflicts.append(
                {
                    "kind": "identity",
                    "incoming_key": key,
                    "current_key": best.current_key,
                    "message": "Family match requires review.",
                }
            )

    # 6. Events and citations inside matched parents.
    def match_children(
        parent_incoming: CanonicalRecord,
        parent_current: CanonicalRecord,
        field_name: str,
        object_type: str,
    ) -> None:
        incoming_children = [
            incoming.records[child_key]
            for child_key in parent_incoming.refs.get(field_name, [])
            if child_key in incoming.records
            and incoming.records[child_key].object_type == object_type
            and child_key not in matches
        ]
        current_children = [
            current.records[child_key]
            for child_key in parent_current.refs.get(field_name, [])
            if child_key in current.records
            and current.records[child_key].object_type == object_type
            and child_key not in used_current
        ]
        scored_pairs: list[MatchCandidate] = []
        for incoming_child in incoming_children:
            for current_child in current_children:
                if object_type == "event":
                    score, features = _event_score(incoming_child, current_child)
                else:
                    score, features = _citation_score(
                        incoming_child, current_child, matches
                    )
                if score >= options.fuzzy_threshold:
                    scored_pairs.append(
                        _candidate(
                            incoming_child,
                            current_child,
                            score,
                            object_type,
                            features,
                        )
                    )
        assignments, _ = assign_one_to_one(scored_pairs, options=options)
        pairs_by_incoming: dict[str, int] = {}
        pairs_by_current: dict[str, int] = {}
        for pair in scored_pairs:
            pairs_by_incoming[pair.incoming_key] = (
                pairs_by_incoming.get(pair.incoming_key, 0) + 1
            )
            pairs_by_current[pair.current_key] = (
                pairs_by_current.get(pair.current_key, 0) + 1
            )
        for incoming_key, candidate in sorted(assignments.items()):
            # An undated event whose exact type is the only candidate on
            # both sides of an already-matched parent is unambiguous even
            # though it has a single feature.
            unique_exact_type = (
                candidate.features == {"type": 1.0}
                and pairs_by_incoming.get(incoming_key) == 1
                and pairs_by_current.get(candidate.current_key) == 1
            )
            if candidate.score >= options.auto_match_threshold and (
                len(candidate.features) >= 2 or unique_exact_type
            ):
                record_match(
                    incoming.records[incoming_key],
                    current.records[candidate.current_key],
                    method=f"{object_type}_in_parent",
                    score=candidate.score,
                    confidence="auto",
                    features=candidate.features,
                    candidates=[candidate],
                )
            else:
                matches[incoming_key] = MatchInfo(
                    incoming_key=incoming_key,
                    current_key=None,
                    method=f"{object_type}_in_parent",
                    score=candidate.score,
                    confidence="review",
                    features=candidate.features,
                    candidates=[candidate],
                    conflict="identity",
                )
                conflicts.append(
                    {
                        "kind": "identity",
                        "incoming_key": incoming_key,
                        "current_key": candidate.current_key,
                        "message": f"{object_type.title()} match requires review.",
                    }
                )

    for key in sorted(list(matches)):
        info = matches[key]
        if info.current_key is None:
            continue
        incoming_record = incoming.records[key]
        current_record = current.records[info.current_key]
        if incoming_record.object_type in {"person", "family"}:
            match_children(
                incoming_record, current_record, "event_ref_list", "event"
            )
            match_children(
                incoming_record, current_record, "citation_list", "citation"
            )
    # Events matched in the pass above can themselves carry citations.
    for key in sorted(list(matches)):
        info = matches[key]
        if info.current_key is None:
            continue
        incoming_record = incoming.records[key]
        current_record = current.records[info.current_key]
        if incoming_record.object_type == "event":
            match_children(
                incoming_record, current_record, "citation_list", "citation"
            )

    # 7. Second person pass using family context to resolve review cases.
    for key in sorted(incoming.records):
        record = incoming.records[key]
        if record.object_type != "person":
            continue
        existing_info = matches.get(key)
        if existing_info is None or existing_info.current_key is not None:
            continue
        if not existing_info.candidates:
            continue
        best_candidate: MatchCandidate | None = None
        best_score = existing_info.score
        for candidate in existing_info.candidates:
            candidate_record = current.records.get(candidate.current_key)
            if candidate_record is None or candidate_record.key in used_current:
                continue
            score, features = score_person(
                record, candidate_record, weights=active_weights
            )
            if score > best_score:
                best_score = score
                best_candidate = _candidate(
                    record, candidate_record, score, "family_context", features
                )
        if (
            best_candidate is not None
            and best_score >= options.auto_match_threshold
            and _has_strong_feature(best_candidate.features)
        ):
            record_match(
                record,
                current.records[best_candidate.current_key],
                method="family_context",
                score=best_score,
                confidence="auto",
                features=best_candidate.features,
                candidates=existing_info.candidates,
            )

    # Generic fuzzy matching for remaining non-person records.
    if options.allow_fuzzy:
        for key in sorted(incoming.records):
            record = incoming.records[key]
            if key in matches or record.object_type in {
                "person",
                "family",
                "event",
                "citation",
            }:
                continue
            scored = []
            for current_key in index["by_type"].get(record.object_type, []):
                if current_key in used_current:
                    continue
                current_record = current.records[current_key]
                score, features = _generic_score(record, current_record)
                if score >= options.fuzzy_threshold:
                    scored.append(
                        _candidate(
                            record,
                            current_record,
                            score,
                            f"fuzzy_{record.object_type}",
                            features,
                        )
                    )
            scored.sort(key=lambda item: (-item.score, item.current_key))
            if not scored:
                continue
            best = scored[0]
            runner_up = scored[1].score if len(scored) > 1 else 0.0
            if (
                best.score >= options.auto_match_threshold
                and best.score - runner_up >= options.match_margin
            ):
                record_match(
                    record,
                    current.records[best.current_key],
                    method=f"fuzzy_{record.object_type}",
                    score=best.score,
                    confidence="auto",
                    features=best.features,
                    candidates=scored[: options.max_candidates],
                )
            else:
                matches[key] = MatchInfo(
                    incoming_key=key,
                    current_key=None,
                    method=f"fuzzy_{record.object_type}",
                    score=best.score,
                    confidence="review",
                    features=best.features,
                    candidates=scored[: options.max_candidates],
                    conflict="identity",
                )
                conflicts.append(
                    {
                        "kind": "identity",
                        "incoming_key": key,
                        "current_key": best.current_key,
                        "message": f"{record.object_type.title()} match requires review.",
                    }
                )

    # Detect duplicate claims made by deterministic passes too.
    by_current: dict[str, list[str]] = {}
    for incoming_key, info in matches.items():
        if info.current_key is not None:
            by_current.setdefault(info.current_key, []).append(incoming_key)
    for current_key, incoming_keys in sorted(by_current.items()):
        if len(incoming_keys) < 2:
            continue
        incoming_keys.sort(
            key=lambda key: (
                -(matches[key].score),
                key,
            )
        )
        keeper = incoming_keys[0]
        for duplicate_key in incoming_keys[1:]:
            info = matches[duplicate_key]
            info.current_key = None
            info.confidence = "review"
            info.conflict = "duplicate_identity"
            used_current.discard(current_key)
            conflicts.append(
                {
                    "kind": "duplicate_identity",
                    "incoming_key": duplicate_key,
                    "current_key": current_key,
                    "claimed_by": keeper,
                    "message": (
                        "Two incoming records claim the same current record; "
                        "resolve the duplicate identity before applying."
                    ),
                }
            )

    matched_current = {
        info.current_key for info in matches.values() if info.current_key is not None
    }
    unmatched_incoming = [
        key for key in sorted(incoming.records) if key not in matches
    ]
    unmatched_current = [
        key for key in sorted(current.records) if key not in matched_current
    ]
    method_counts: dict[str, int] = {}
    for info in matches.values():
        method_counts[info.method] = method_counts.get(info.method, 0) + 1
    stats = {
        "incoming": len(incoming.records),
        "current": len(current.records),
        "matched": len(matched_current),
        "unmatched_incoming": len(unmatched_incoming),
        "unmatched_current": len(unmatched_current),
        "match_methods": method_counts,
        "conflicts": len(conflicts),
        "learned_weights": learned_applied,
        "thresholds": {
            "fuzzy": options.fuzzy_threshold,
            "auto": options.auto_match_threshold,
            "margin": options.match_margin,
            "duplicate": DEFAULT_DUPLICATE_THRESHOLDS,
        },
    }
    return MatchPlan(
        matches=matches,
        unmatched_incoming=unmatched_incoming,
        unmatched_current=unmatched_current,
        conflicts=conflicts,
        stats=stats,
    )


# Convenience wrappers named in the implementation plan.
def match_people(
    incoming: TreeSnapshot,
    current: TreeSnapshot,
    *,
    options: MatchOptions | dict[str, Any] | None = None,
    weights: dict[str, float] | None = None,
) -> MatchPlan:
    return match_records(incoming, current, options=options, weights=weights)


def match_families(
    incoming: TreeSnapshot,
    current: TreeSnapshot,
    *,
    options: MatchOptions | dict[str, Any] | None = None,
    weights: dict[str, float] | None = None,
) -> MatchPlan:
    return match_records(incoming, current, options=options, weights=weights)


def match_events(
    incoming: TreeSnapshot,
    current: TreeSnapshot,
    *,
    options: MatchOptions | dict[str, Any] | None = None,
    weights: dict[str, float] | None = None,
) -> MatchPlan:
    return match_records(incoming, current, options=options, weights=weights)


def match_sources(
    incoming: TreeSnapshot,
    current: TreeSnapshot,
    *,
    options: MatchOptions | dict[str, Any] | None = None,
    weights: dict[str, float] | None = None,
) -> MatchPlan:
    return match_records(incoming, current, options=options, weights=weights)


def match_places(
    incoming: TreeSnapshot,
    current: TreeSnapshot,
    *,
    options: MatchOptions | dict[str, Any] | None = None,
    weights: dict[str, float] | None = None,
) -> MatchPlan:
    return match_records(incoming, current, options=options, weights=weights)


def match_notes(
    incoming: TreeSnapshot,
    current: TreeSnapshot,
    *,
    options: MatchOptions | dict[str, Any] | None = None,
    weights: dict[str, float] | None = None,
) -> MatchPlan:
    return match_records(incoming, current, options=options, weights=weights)


def match_media(
    incoming: TreeSnapshot,
    current: TreeSnapshot,
    *,
    options: MatchOptions | dict[str, Any] | None = None,
    weights: dict[str, float] | None = None,
) -> MatchPlan:
    return match_records(incoming, current, options=options, weights=weights)


def match_citations(
    incoming: TreeSnapshot,
    current: TreeSnapshot,
    *,
    options: MatchOptions | dict[str, Any] | None = None,
    weights: dict[str, float] | None = None,
) -> MatchPlan:
    return match_records(incoming, current, options=options, weights=weights)


__all__ = [
    "MatchCandidate",
    "MatchInfo",
    "MatchOptions",
    "MatchPlan",
    "PERSON_WEIGHTS",
    "assign_one_to_one",
    "build_candidate_index",
    "learned_person_weights",
    "match_citations",
    "match_events",
    "match_families",
    "match_media",
    "match_notes",
    "match_people",
    "match_places",
    "match_records",
    "match_sources",
    "media_identity_keys",
    "score_person",
]
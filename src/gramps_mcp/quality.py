from __future__ import annotations

import json
import math
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Annotated, Any, Literal, Mapping, Sequence, cast

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .media import checksum_hex, checksum_matches, normalize_checksum
from .shared import OBJECT_PATHS, client, pagination, tool_errors


DEFAULT_DUPLICATE_THRESHOLDS = {
    "person": 0.82,
    "place": 0.75,
    "source": 0.70,
    "media": 0.55,
    "family": 0.80,
}

# Deterministic person-duplicate feature weights.  Learned weights use the
# same canonical names and are only consumed when GRAMPS_MCP_LEARNING is on.
DUPLICATE_PERSON_WEIGHTS = {
    "surname": 0.35,
    "given": 0.35,
    "birth": 0.15,
    "death": 0.10,
    "birth_place": 0.05,
}

_DUPLICATE_SELECTS = {
    "person": [
        "handle",
        "gramps_id",
        "primary_name.first_name",
        "primary_name.surname_list[0].surname",
        "birth.date",
        "death.date",
        "birth.place.title",
    ],
    "place": [
        "handle",
        "gramps_id",
        "name.value",
        "place_type",
        "lat",
        "long",
        "title",
    ],
    "source": [
        "handle",
        "gramps_id",
        "title",
        "author",
        "pubinfo",
        "abbrev",
    ],
    "media": [
        "handle",
        "gramps_id",
        "desc",
        "path",
        "mime",
        "checksum",
    ],
    "family": [
        "handle",
        "gramps_id",
        "father_handle",
        "mother_handle",
        "child_ref_list",
        "type",
        "father.surname as father_surname",
        "mother.surname as mother_surname",
    ],
}


def _type_string(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("string") or value.get("value") or "")
    return str(value or "")


def _basename(path: Any) -> str:
    text = str(path or "").replace("\\", "/")
    return text.rsplit("/", 1)[-1]


def _jaccard(left: set[str], right: set[str]) -> float:
    if not left and not right:
        return 0.0
    union = left | right
    return len(left & right) / len(union) if union else 0.0


def _child_handles(value: Any) -> set[str]:
    handles: set[str] = set()
    if not isinstance(value, list):
        return handles
    for item in value:
        if isinstance(item, str):
            handles.add(item)
        elif isinstance(item, dict):
            ref = item.get("ref") or item.get("handle")
            if isinstance(ref, str):
                handles.add(ref)
    return handles


def _normalize_duplicate_record(
    object_type: str, item: dict[str, Any]
) -> dict[str, Any]:
    if object_type == "person":
        return {
            "handle": item.get("handle"),
            "gramps_id": item.get("gramps_id"),
            "given_name": item.get("primary_name.first_name"),
            "surname": item.get("primary_name.surname_list[0].surname"),
            "birth_year": _year((item.get("birth.date") or {}).get("year")),
            "death_year": _year((item.get("death.date") or {}).get("year")),
            "birth_place": item.get("birth.place.title"),
        }
    if object_type == "place":
        return {
            "handle": item.get("handle"),
            "gramps_id": item.get("gramps_id"),
            "name": item.get("name.value"),
            "place_type": _type_string(item.get("place_type")),
            "lat": item.get("lat"),
            "long": item.get("long"),
            "title": item.get("title"),
        }
    if object_type == "source":
        return {
            "handle": item.get("handle"),
            "gramps_id": item.get("gramps_id"),
            "title": item.get("title"),
            "author": item.get("author"),
            "pubinfo": item.get("pubinfo"),
            "abbrev": item.get("abbrev"),
        }
    if object_type == "media":
        return {
            "handle": item.get("handle"),
            "gramps_id": item.get("gramps_id"),
            "desc": item.get("desc"),
            "path": item.get("path"),
            "mime": item.get("mime"),
            "checksum": normalize_checksum(item.get("checksum")),
        }
    return {
        "handle": item.get("handle"),
        "gramps_id": item.get("gramps_id"),
        "father_handle": item.get("father_handle"),
        "mother_handle": item.get("mother_handle"),
        "child_ref_list": item.get("child_ref_list"),
        "type": _type_string(item.get("type")),
        "father_surname": item.get("father_surname") or item.get("father.surname"),
        "mother_surname": item.get("mother_surname") or item.get("mother.surname"),
    }


def _duplicate_evidence(
    object_type: str,
    left: dict[str, Any],
    right: dict[str, Any],
    *,
    weights: dict[str, float] | None = None,
) -> tuple[float, dict[str, Any]]:
    if object_type == "person":
        evidence = {
            "surname": round(_similarity(left.get("surname"), right.get("surname")), 4),
            "given_name": round(
                _similarity(left.get("given_name"), right.get("given_name")), 4
            ),
            "birth_year_match": bool(
                left.get("birth_year")
                and left.get("birth_year") == right.get("birth_year")
            ),
            "death_year_match": bool(
                left.get("death_year")
                and left.get("death_year") == right.get("death_year")
            ),
            "birth_place": round(
                _similarity(left.get("birth_place"), right.get("birth_place")), 4
            ),
        }
        score = _duplicate_score(left, right, weights=weights)
        return score, evidence
    if object_type == "place":
        name = _similarity(left.get("name"), right.get("name"))
        coordinates = (
            1.0
            if left.get("lat")
            and left.get("long")
            and left.get("lat") == right.get("lat")
            and left.get("long") == right.get("long")
            else 0.0
        )
        place_type = _similarity(left.get("place_type"), right.get("place_type"))
        score = round(0.60 * name + 0.25 * coordinates + 0.15 * place_type, 4)
        return score, {
            "name": round(name, 4),
            "coordinates": coordinates,
            "place_type": round(place_type, 4),
        }
    if object_type == "source":
        title = _similarity(left.get("title"), right.get("title"))
        author = _similarity(left.get("author"), right.get("author"))
        pubinfo = _similarity(left.get("pubinfo"), right.get("pubinfo"))
        abbrev = _similarity(left.get("abbrev"), right.get("abbrev"))
        score = round(
            0.60 * title + 0.20 * author + 0.10 * pubinfo + 0.10 * abbrev,
            4,
        )
        return score, {
            "title": round(title, 4),
            "author": round(author, 4),
            "pubinfo": round(pubinfo, 4),
            "abbrev": round(abbrev, 4),
        }
    if object_type == "media":
        checksum_match = checksum_matches(
            left.get("checksum"), right.get("checksum")
        )
        desc = _similarity(left.get("desc"), right.get("desc"))
        basename = _similarity(
            _basename(left.get("path")), _basename(right.get("path"))
        )
        mime = _similarity(left.get("mime"), right.get("mime"))
        if left.get("checksum") and right.get("checksum"):
            score = round(
                0.55 * (1.0 if checksum_match else 0.0)
                + 0.20 * desc
                + 0.15 * basename
                + 0.10 * mime,
                4,
            )
        else:
            score = round(0.45 * desc + 0.35 * basename + 0.20 * mime, 4)
        return score, {
            "checksum_match": checksum_match,
            "description": round(desc, 4),
            "basename": round(basename, 4),
            "mime": round(mime, 4),
        }
    father = _similarity(left.get("father_surname"), right.get("father_surname"))
    mother = _similarity(left.get("mother_surname"), right.get("mother_surname"))
    child_jaccard = _jaccard(
        _child_handles(left.get("child_ref_list")),
        _child_handles(right.get("child_ref_list")),
    )
    family_type = _similarity(left.get("type"), right.get("type"))
    score = round(
        0.40 * father + 0.40 * mother + 0.10 * child_jaccard + 0.10 * family_type,
        4,
    )
    return score, {
        "father_surname": round(father, 4),
        "mother_surname": round(mother, 4),
        "child_jaccard": round(child_jaccard, 4),
        "type": round(family_type, 4),
    }


def _completeness(record: dict[str, Any]) -> int:
    ignored = {"handle", "gramps_id"}
    return sum(
        1
        for key, value in record.items()
        if key not in ignored
        and value is not None
        and value != ""
        and value != []
        and value != {}
    )


def _suggested_phoenix(left: dict[str, Any], right: dict[str, Any]) -> str | None:
    left_handle = left.get("handle")
    right_handle = right.get("handle")
    if not isinstance(left_handle, str) or not isinstance(right_handle, str):
        return left_handle if isinstance(left_handle, str) else right_handle
    left_key = (-_completeness(left), left_handle)
    right_key = (-_completeness(right), right_handle)
    return left_handle if left_key <= right_key else right_handle


@dataclass(frozen=True, slots=True)
class _Component:
    name: str
    weight: float
    kind: Literal["similarity", "exact", "jaccard"]


_PERSON_COMPONENTS = (
    _Component("surname", 0.35, "similarity"),
    _Component("given_name", 0.35, "similarity"),
    _Component("birth_year", 0.15, "exact"),
    _Component("death_year", 0.10, "exact"),
    _Component("birth_place", 0.05, "similarity"),
)
_PLACE_COMPONENTS = (
    _Component("name", 0.60, "similarity"),
    _Component("coordinates", 0.25, "exact"),
    _Component("place_type", 0.15, "similarity"),
)
_SOURCE_COMPONENTS = (
    _Component("title", 0.60, "similarity"),
    _Component("author", 0.20, "similarity"),
    _Component("pubinfo", 0.10, "similarity"),
    _Component("abbrev", 0.10, "similarity"),
)
_MEDIA_CHECKSUM_COMPONENTS = (
    _Component("checksum", 0.55, "exact"),
    _Component("desc", 0.20, "similarity"),
    _Component("basename", 0.15, "similarity"),
    _Component("mime", 0.10, "similarity"),
)
_MEDIA_PLAIN_COMPONENTS = (
    _Component("desc", 0.45, "similarity"),
    _Component("basename", 0.35, "similarity"),
    _Component("mime", 0.20, "similarity"),
)
_FAMILY_COMPONENTS = (
    _Component("father_surname", 0.40, "similarity"),
    _Component("mother_surname", 0.40, "similarity"),
    _Component("child", 0.10, "jaccard"),
    _Component("type", 0.10, "similarity"),
)
_COMPONENTS = {
    "person": _PERSON_COMPONENTS,
    "place": _PLACE_COMPONENTS,
    "source": _SOURCE_COMPONENTS,
    "family": _FAMILY_COMPONENTS,
}


def _component_series(
    object_type: str, name: str, records: list[dict[str, Any]]
) -> list[Any]:
    if name == "coordinates":
        return [
            (record.get("lat"), record.get("long"))
            if record.get("lat") and record.get("long")
            else None
            for record in records
        ]
    if name == "checksum":
        return [
            checksum_hex(record.get("checksum")) or None
            for record in records
        ]
    if name == "basename":
        return [_basename(record.get("path")) for record in records]
    if name == "child":
        return [_child_handles(record.get("child_ref_list")) for record in records]
    return [record.get(name) for record in records]


def _all_pairs(count: int) -> set[int]:
    return {
        left * count + right
        for left in range(count)
        for right in range(left + 1, count)
    }


def _similarity_pairs(values: Sequence[Any], threshold: float) -> set[int]:
    """Return a superset of pairs whose SequenceMatcher ratio meets threshold.

    Character multisets are prefix-filtered in length bands.  The filter is
    exact: any pair with ratio >= threshold shares a prefix character, so no
    true candidate is lost.  A length upper bound removes impossible pairs.
    """

    texts = [str(value or "").lower() for value in values]
    count = len(texts)
    if count < 2:
        return set()
    lengths = [len(text) for text in texts]
    if threshold <= 0:
        postings: dict[str, list[int]] = {}
        for index, text in enumerate(texts):
            for char in set(text):
                postings.setdefault(char, []).append(index)
        pairs: set[int] = set()
        for indices in postings.values():
            for position, left in enumerate(indices):
                for right in indices[position + 1 :]:
                    pairs.add(left * count + right)
        return pairs

    threshold = min(float(threshold), 1.0)
    width = 8
    bands: dict[int, list[int]] = {}
    for index, length in enumerate(lengths):
        if length:
            bands.setdefault(length // width, []).append(index)
    if not bands:
        return set()
    frequencies: Counter[str] = Counter()
    for text in texts:
        frequencies.update(text)
    order = {
        char: position
        for position, (char, _frequency) in enumerate(
            sorted(frequencies.items(), key=lambda item: (item[1], item[0]))
        )
    }
    sorted_chars = {
        index: sorted(Counter(text).elements(), key=lambda char: order[char])
        for index, text in enumerate(texts)
        if text
    }
    pairs = set()
    band_ids = sorted(bands)
    for offset, first_band in enumerate(band_ids):
        for second_band in band_ids[offset:]:
            low_first = first_band * width
            low_second = second_band * width
            overlap = max(
                1,
                math.ceil(threshold * (low_first + low_second) / 2.0 - 1e-12),
            )
            index_postings: dict[str, list[int]] = {}
            for right in bands[second_band]:
                prefix_length = lengths[right] - overlap + 1
                if prefix_length <= 0:
                    continue
                for char in set(sorted_chars[right][:prefix_length]):
                    index_postings.setdefault(char, []).append(right)
            for left in bands[first_band]:
                prefix_length = lengths[left] - overlap + 1
                if prefix_length <= 0:
                    continue
                candidates: set[int] = set()
                for char in set(sorted_chars[left][:prefix_length]):
                    candidates.update(index_postings.get(char, ()))
                for right in candidates:
                    if left == right:
                        continue
                    low, high = (left, right) if left < right else (right, left)
                    if 2 * min(lengths[low], lengths[high]) < threshold * (
                        lengths[low] + lengths[high]
                    ):
                        continue
                    pairs.add(low * count + high)
    return pairs


def _exact_pairs(values: Sequence[Any]) -> set[int]:
    postings: dict[Any, list[int]] = {}
    for index, value in enumerate(values):
        if value is None or value == "":
            continue
        postings.setdefault(value, []).append(index)
    count = len(values)
    pairs: set[int] = set()
    for indices in postings.values():
        for position, left in enumerate(indices):
            for right in indices[position + 1 :]:
                pairs.add(left * count + right)
    return pairs


def _jaccard_positive_pairs(values: Sequence[set[str]]) -> set[int]:
    postings: dict[str, list[int]] = {}
    for index, handles in enumerate(values):
        for handle in handles:
            postings.setdefault(handle, []).append(index)
    count = len(values)
    pairs: set[int] = set()
    for indices in postings.values():
        for position, left in enumerate(indices):
            for right in indices[position + 1 :]:
                pairs.add(left * count + right)
    return pairs


def _similarity_pairs_for_records(values: Sequence[Any], threshold: float) -> set[int]:
    """Expand similarity pairs over unique field values back to records."""

    groups: dict[str, list[int]] = {}
    for index, value in enumerate(values):
        groups.setdefault(str(value or "").lower(), []).append(index)
    unique = list(groups)
    unique_pairs = _similarity_pairs(unique, threshold)
    count = len(values)
    pairs: set[int] = set()
    for code in unique_pairs:
        left_value, right_value = divmod(code, len(unique))
        for left in groups[unique[left_value]]:
            for right in groups[unique[right_value]]:
                low, high = (left, right) if left < right else (right, left)
                pairs.add(low * count + high)
    for value, indices in groups.items():
        if not value or len(indices) < 2:
            continue
        for position, left in enumerate(indices):
            for right in indices[position + 1 :]:
                pairs.add(left * count + right)
    return pairs


def _component_pairs(
    component: _Component, values: Sequence[Any], threshold: float
) -> set[int]:
    if component.kind == "similarity":
        return _similarity_pairs_for_records(values, threshold)
    if component.kind == "exact":
        return _exact_pairs(values)
    return _jaccard_positive_pairs(values)


def _blocking_conditions(
    components: Sequence[_Component], threshold: float
) -> tuple[dict[str, float], list[list[_Component]]]:
    """Derive admissible per-field bounds and positive-subset conditions."""

    required = max(0.0, threshold - 0.00005)
    weighted_components = [
        component for component in components if component.weight > 0
    ]
    total_weight = sum(component.weight for component in weighted_components)
    bounds: dict[str, float] = {}
    for component in weighted_components:
        bound = (required - (total_weight - component.weight)) / component.weight
        if bound > 0:
            bounds[component.name] = min(bound, 1.0)

    valid_masks: list[int] = []
    for mask in range(1 << len(components)):
        weight = sum(
            component.weight
            for index, component in enumerate(components)
            if mask & (1 << index)
        )
        if weight < required - 1e-12:
            valid_masks.append(mask)
    maximal = [
        mask
        for mask in valid_masks
        if not any(mask != other and mask | other == other for other in valid_masks)
    ]
    complements = [
        [
            component
            for index, component in enumerate(components)
            if not mask & (1 << index)
        ]
        for mask in maximal
    ]
    return bounds, complements


def _similarity_groups(values: Sequence[Any]) -> dict[str, list[int]]:
    groups: dict[str, list[int]] = {}
    for index, value in enumerate(values):
        groups.setdefault(str(value or "").lower(), []).append(index)
    return groups


def _estimate_similarity_pairs(values: Sequence[Any], threshold: float) -> int:
    groups = _similarity_groups(values)
    unique = list(groups)
    total = 0
    for code in _similarity_pairs(unique, threshold):
        left, right = divmod(code, len(unique))
        total += len(groups[unique[left]]) * len(groups[unique[right]])
    for value, indices in groups.items():
        if value:
            total += len(indices) * (len(indices) - 1) // 2
    return total


def _estimate_exact_pairs(values: Sequence[Any]) -> int:
    groups: dict[Any, int] = {}
    for value in values:
        if value is None or value == "":
            continue
        groups[value] = groups.get(value, 0) + 1
    return sum(count * (count - 1) // 2 for count in groups.values())


def _estimate_jaccard_pairs(values: Sequence[set[str]]) -> int:
    counts: dict[str, int] = {}
    for handles in values:
        for handle in handles:
            counts[handle] = counts.get(handle, 0) + 1
    return sum(count * (count - 1) // 2 for count in counts.values())


def _estimate_component_pairs(
    component: _Component, values: Sequence[Any], threshold: float
) -> int:
    if component.kind == "similarity":
        return _estimate_similarity_pairs(values, threshold)
    if component.kind == "exact":
        return _estimate_exact_pairs(values)
    return _estimate_jaccard_pairs(values)


def _component_possible(
    component: _Component,
    left_index: int,
    right_index: int,
    threshold: float,
    similarity_info: dict[str, tuple[list[str], list[Counter[str]], list[set[str]]]],
    values: dict[str, list[Any]],
) -> bool:
    left = values[component.name][left_index]
    right = values[component.name][right_index]
    if component.kind == "exact":
        if left is None or left == "":
            return False
        return left == right
    if component.kind == "jaccard":
        if threshold <= 0:
            return bool(left & right)
        return _jaccard(left, right) >= threshold
    texts, counts, char_sets = similarity_info[component.name]
    left_text = texts[left_index]
    right_text = texts[right_index]
    if not left_text or not right_text:
        return False
    if threshold > 0:
        left_length = len(left_text)
        right_length = len(right_text)
        if (
            2.0 * min(left_length, right_length) / (left_length + right_length)
            < threshold
        ):
            return False
        left_counts = counts[left_index]
        right_counts = counts[right_index]
        if len(left_counts) > len(right_counts):
            left_counts, right_counts = right_counts, left_counts
        overlap = sum(
            min(count, right_counts.get(char, 0)) for char, count in left_counts.items()
        )
        if 2.0 * overlap / (len(left_text) + len(right_text)) < threshold:
            return False
    return bool(char_sets[left_index] & char_sets[right_index])


def _candidate_pairs_for_components(
    object_type: str,
    components: Sequence[_Component],
    records: list[dict[str, Any]],
    threshold: float,
) -> set[int]:
    values = {
        component.name: _component_series(object_type, component.name, records)
        for component in components
    }
    bounds, complements = _blocking_conditions(components, threshold)
    bounded_names = set(bounds)
    conditions: list[tuple[str, Any]] = [
        ("bound", (component, bound))
        for component in components
        for bound in [bounds.get(component.name)]
        if bound is not None
    ]
    seen_positive: set[frozenset[str]] = set()
    for complement in complements:
        if not complement:
            continue
        if any(component.name in bounded_names for component in complement):
            # A positive lower bound already implies this condition.
            continue
        key = frozenset(component.name for component in complement)
        if key in seen_positive:
            continue
        seen_positive.add(key)
        conditions.append(("positive", complement))
    if not conditions:
        return _all_pairs(len(records))

    similarity_info: dict[
        str, tuple[list[str], list[Counter[str]], list[set[str]]]
    ] = {}
    for component in components:
        if component.kind != "similarity":
            continue
        texts = [str(value or "").lower() for value in values[component.name]]
        counts = [Counter(text) for text in texts]
        similarity_info[component.name] = (
            texts,
            counts,
            [set(text) for text in texts],
        )

    def estimate(condition: tuple[str, Any]) -> int:
        kind, payload = condition
        if kind == "bound":
            component, bound = payload
            return _estimate_component_pairs(component, values[component.name], bound)
        return sum(
            _estimate_component_pairs(component, values[component.name], 0.0)
            for component in payload
        )

    chosen = min(conditions, key=estimate)
    chosen_kind, chosen_payload = chosen
    if chosen_kind == "bound":
        component, bound = chosen_payload
        candidate_pairs = _component_pairs(component, values[component.name], bound)
    else:
        candidate_pairs = set()
        for component in chosen_payload:
            candidate_pairs |= _component_pairs(component, values[component.name], 0.0)

    check_cache: dict[tuple[Any, ...], bool] = {}

    def possible(
        component: _Component,
        left_index: int,
        right_index: int,
        needed: float,
    ) -> bool:
        left_value = values[component.name][left_index]
        right_value = values[component.name][right_index]
        cache_key: tuple[Any, ...] | None
        try:
            cache_key = (
                component.name,
                left_value,
                right_value,
                needed,
            )
            hash(cache_key)
        except TypeError:
            cache_key = None
        if cache_key is not None and cache_key in check_cache:
            return check_cache[cache_key]
        result = _component_possible(
            component,
            left_index,
            right_index,
            needed,
            similarity_info,
            values,
        )
        if cache_key is not None:
            check_cache[cache_key] = result
        return result

    result: set[int] = set()
    for code in candidate_pairs:
        left, right = divmod(code, len(records))
        matched = True
        for kind, payload in conditions:
            if kind == "bound":
                component, bound = payload
                if not possible(component, left, right, bound):
                    matched = False
                    break
            elif not any(
                possible(component, left, right, 0.0) for component in payload
            ):
                matched = False
                break
        if matched:
            result.add(code)
    return result


def _blocked_candidate_pairs(
    object_type: str,
    records: list[dict[str, Any]],
    threshold: float,
    *,
    weights: dict[str, float] | None = None,
) -> set[int]:
    if object_type == "person":
        return _candidate_pairs_for_components(
            object_type,
            _person_components(weights),
            records,
            threshold,
        )
    if object_type != "media":
        return _candidate_pairs_for_components(
            object_type, _COMPONENTS[object_type], records, threshold
        )
    checksum_values = _component_series("media", "checksum", records)
    checksum_pairs = _candidate_pairs_for_components(
        "media", _MEDIA_CHECKSUM_COMPONENTS, records, threshold
    )
    plain_pairs = _candidate_pairs_for_components(
        "media", _MEDIA_PLAIN_COMPONENTS, records, threshold
    )
    count = len(records)
    result: set[int] = set()
    for code in checksum_pairs:
        left, right = divmod(code, count)
        if checksum_values[left] and checksum_values[right]:
            result.add(code)
    for code in plain_pairs:
        left, right = divmod(code, count)
        if not (checksum_values[left] and checksum_values[right]):
            result.add(code)
    return result


@lru_cache(maxsize=100_000)
def _char_counts(value: str) -> Counter[str]:
    return Counter(value)


def _similarity_upper_bound(left: Any, right: Any) -> float:
    """Admissible SequenceMatcher bound from character-multiset overlap."""

    left_text = str(left or "").lower()
    right_text = str(right or "").lower()
    if not left_text or not right_text:
        return 0.0
    left_counts = _char_counts(left_text)
    right_counts = _char_counts(right_text)
    if len(left_counts) > len(right_counts):
        left_counts, right_counts = right_counts, left_counts
    overlap = sum(
        min(count, right_counts.get(char, 0)) for char, count in left_counts.items()
    )
    return 2.0 * overlap / (len(left_text) + len(right_text))


def _length_similarity_bound(left: Any, right: Any) -> float:
    left_text = str(left or "")
    right_text = str(right or "")
    if not left_text or not right_text:
        return 0.0
    return (
        2.0 * min(len(left_text), len(right_text)) / (len(left_text) + len(right_text))
    )


def _person_components(
    weights: dict[str, float] | None = None,
) -> tuple[_Component, ...]:
    """Return person blocking components for the active weight vector."""

    if not weights:
        return _PERSON_COMPONENTS
    canonical = {
        "surname": float(weights.get("surname", 0.0)),
        "given": float(weights.get("given", weights.get("given_name", 0.0))),
        "birth": float(weights.get("birth", 0.0)),
        "death": float(weights.get("death", 0.0)),
        "birth_place": float(weights.get("birth_place", 0.0)),
    }
    total = sum(max(0.0, value) for value in canonical.values())
    if total <= 0:
        return _PERSON_COMPONENTS
    return (
        _Component("surname", max(0.0, canonical["surname"]) / total, "similarity"),
        _Component("given_name", max(0.0, canonical["given"]) / total, "similarity"),
        _Component("birth_year", max(0.0, canonical["birth"]) / total, "exact"),
        _Component("death_year", max(0.0, canonical["death"]) / total, "exact"),
        _Component(
            "birth_place",
            max(0.0, canonical["birth_place"]) / total,
            "similarity",
        ),
    )


def _pair_upper_bound(
    object_type: str,
    left: Mapping[str, Any],
    right: Mapping[str, Any],
    *,
    weights: dict[str, float] | None = None,
) -> float:
    """Cheap admissible score bound used before full evidence scoring.

    When learned person weights are active, the bound uses the same
    coefficients as the scorer so a pair that can pass the learned threshold
    is never pruned by a deterministic-only bound.
    """

    if object_type == "person":
        birth = bool(
            left.get("birth_year") and left.get("birth_year") == right.get("birth_year")
        )
        death = bool(
            left.get("death_year") and left.get("death_year") == right.get("death_year")
        )
        components = _person_components(weights)
        values = {
            "surname": _similarity_upper_bound(
                left.get("surname"), right.get("surname")
            ),
            "given_name": _similarity_upper_bound(
                left.get("given_name"), right.get("given_name")
            ),
            "birth_year": float(birth),
            "death_year": float(death),
            "birth_place": _similarity_upper_bound(
                left.get("birth_place"), right.get("birth_place")
            ),
        }
        return min(
            1.0,
            sum(
                component.weight * values[component.name]
                for component in components
            )
            + 1e-6,
        )
    if object_type == "place":
        coordinates = bool(
            left.get("lat")
            and left.get("long")
            and left.get("lat") == right.get("lat")
            and left.get("long") == right.get("long")
        )
        return (
            0.60 * _similarity_upper_bound(left.get("name"), right.get("name"))
            + 0.25 * coordinates
            + 0.15
            * _similarity_upper_bound(left.get("place_type"), right.get("place_type"))
        )
    if object_type == "source":
        return (
            0.60 * _similarity_upper_bound(left.get("title"), right.get("title"))
            + 0.20 * _similarity_upper_bound(left.get("author"), right.get("author"))
            + 0.10 * _similarity_upper_bound(left.get("pubinfo"), right.get("pubinfo"))
            + 0.10 * _similarity_upper_bound(left.get("abbrev"), right.get("abbrev"))
        )
    if object_type == "media":
        checksum_match = checksum_matches(
            left.get("checksum"), right.get("checksum")
        )
        if left.get("checksum") and right.get("checksum"):
            return (
                0.55 * checksum_match
                + 0.20 * _similarity_upper_bound(left.get("desc"), right.get("desc"))
                + 0.15
                * _similarity_upper_bound(
                    _basename(left.get("path")),
                    _basename(right.get("path")),
                )
                + 0.10 * _similarity_upper_bound(left.get("mime"), right.get("mime"))
            )
        return (
            0.45 * _similarity_upper_bound(left.get("desc"), right.get("desc"))
            + 0.35
            * _similarity_upper_bound(
                _basename(left.get("path")),
                _basename(right.get("path")),
            )
            + 0.20 * _similarity_upper_bound(left.get("mime"), right.get("mime"))
        )
    father = _similarity_upper_bound(
        left.get("father_surname"), right.get("father_surname")
    )
    mother = _similarity_upper_bound(
        left.get("mother_surname"), right.get("mother_surname")
    )
    child = _jaccard(
        _child_handles(left.get("child_ref_list")),
        _child_handles(right.get("child_ref_list")),
    )
    family_type = _similarity_upper_bound(left.get("type"), right.get("type"))
    return 0.40 * father + 0.40 * mother + 0.10 * child + 0.10 * family_type


async def _query_duplicate_records(
    ctx: Context,
    object_type: str,
    scan_limit: int,
    *,
    where_expr: str | None = None,
    env: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    items: list[dict[str, Any]] = []
    after: str | None = None
    has_more = False
    while len(items) < scan_limit:
        remaining = scan_limit - len(items)
        body: dict[str, Any] = {
            "select": _DUPLICATE_SELECTS[object_type],
            "limit": min(1000, remaining),
            "count": True,
        }
        if where_expr:
            body["where_expr"] = where_expr
        if env:
            body["env"] = env
        if after:
            body["after"] = after
        payload = await client(ctx).post_json(
            f"/api/{OBJECT_PATHS[object_type]}/query/", json=body
        )
        page = payload.get("items", []) if isinstance(payload, dict) else []
        if not isinstance(page, list):
            page = []
        items.extend(item for item in page if isinstance(item, dict))
        next_after = payload.get("next_after") if isinstance(payload, dict) else None
        if not next_after or not page:
            has_more = False
            break
        if len(items) >= scan_limit:
            has_more = True
            break
        if next_after == after:
            has_more = True
            break
        after = str(next_after)
    return items[:scan_limit], has_more


async def gramps_find_duplicate_candidates(
    ctx: Context,
    object_type: Literal["person", "place", "source", "media", "family"],
    threshold: Annotated[float | None, Field(ge=0.5, le=1.0)] = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
    scan_limit: Annotated[int, Field(ge=2, le=2000)] = 500,
    weights: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Find possible duplicate records for review; scores are not proof.

    Candidates never trigger a merge. Inspect both records and their evidence,
    then use gramps_preview_merge or gramps_plan_merge before deciding.
    """

    from .ai_provider import learning_enabled

    if weights is not None and not learning_enabled():
        weights = None
    learned = None
    if weights is None and threshold is None and object_type == "person":
        learned = _learned_duplicate_model(ctx)
    if learned is not None:
        weights = dict(learned.duplicate_weights)
        threshold = learned.duplicate_threshold
    resolved_threshold = (
        DEFAULT_DUPLICATE_THRESHOLDS[object_type] if threshold is None else threshold
    )
    raw_items, has_more = await _query_duplicate_records(ctx, object_type, scan_limit)
    records = [_normalize_duplicate_record(object_type, item) for item in raw_items]
    blocked = _blocked_candidate_pairs(
        object_type, records, resolved_threshold, weights=weights
    )
    candidates: list[dict[str, Any]] = []
    examined_pairs = 0
    required = resolved_threshold - 0.00005
    for code in sorted(blocked):
        left_index, right_index = divmod(code, len(records))
        left = records[left_index]
        right = records[right_index]
        if (
            _pair_upper_bound(object_type, left, right, weights=weights)
            < required
        ):
            continue
        examined_pairs += 1
        score, evidence = _duplicate_evidence(
            object_type, left, right, weights=weights
        )
        if score >= resolved_threshold:
            candidates.append(
                {
                    "score": score,
                    "left": left,
                    "right": right,
                    "evidence": evidence,
                    "suggested_phoenix_handle": _suggested_phoenix(left, right),
                }
            )
    candidates.sort(key=lambda item: cast(float, item["score"]), reverse=True)
    return {
        "object_type": object_type,
        "threshold": resolved_threshold,
        "examined": len(records),
        "examined_pairs": examined_pairs,
        "candidate_pairs": len(blocked),
        "scan_limit": scan_limit,
        "has_more": has_more,
        "candidate_count": len(candidates),
        "candidates_truncated": len(candidates) > limit,
        "weights_applied": bool(weights),
        "learned": learned is not None,
        "candidates": candidates[:limit],
    }


def _similarity(left: str | None, right: str | None) -> float:
    if not left or not right:
        return 0.0
    return SequenceMatcher(None, str(left).lower(), str(right).lower()).ratio()


def _year(value: Any) -> int | None:
    if isinstance(value, int) and value > 0:
        return value
    return None


def _duplicate_score(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
    *,
    weights: dict[str, float] | None = None,
) -> float:
    """Score a person duplicate pair.

    With no explicit weights this is the historical deterministic formula.
    Learned weights use the canonical names in ``DUPLICATE_PERSON_WEIGHTS``
    and are only loaded automatically when ``GRAMPS_MCP_LEARNING`` is on.
    """

    surname = _similarity(left.get("surname"), right.get("surname"))
    given = _similarity(left.get("given_name"), right.get("given_name"))
    birth = (
        1.0
        if left.get("birth_year") and left.get("birth_year") == right.get("birth_year")
        else 0.0
    )
    death = (
        1.0
        if left.get("death_year") and left.get("death_year") == right.get("death_year")
        else 0.0
    )
    place = _similarity(left.get("birth_place"), right.get("birth_place"))
    if weights is None:
        return round(
            0.35 * surname
            + 0.35 * given
            + 0.15 * birth
            + 0.10 * death
            + 0.05 * place,
            4,
        )
    values = {
        "surname": surname,
        "given": given,
        "birth": birth,
        "death": death,
        "birth_place": place,
    }
    total = sum(float(weights.get(name, 0.0)) for name in values)
    if total <= 0:
        return 0.0
    score = sum(
        float(weights.get(name, 0.0)) * value for name, value in values.items()
    )
    return round(score / total, 4)


def _learned_duplicate_model(ctx: Any) -> Any:
    """Return the active learned model only when learning is enabled."""

    from .ai_provider import learning_enabled

    if not learning_enabled():
        return None
    try:
        from .feedback_store import load_active_model

        return load_active_model(ctx)
    except Exception:
        return None


async def gramps_find_duplicate_people(
    ctx: Context,
    surname: Annotated[str | None, Field(min_length=1, max_length=100)] = None,
    threshold: Annotated[float | None, Field(ge=0.5, le=1.0)] = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
    scan_limit: Annotated[int, Field(ge=2, le=10000)] = 1000,
    weights: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Find possible duplicate people using names, dates, and birth places.

    This is a review aid, not proof of duplication. Inspect both records and
    their sources before merging.
    """

    from .ai_provider import learning_enabled

    if weights is not None and not learning_enabled():
        weights = None
    learned = None
    if weights is None and threshold is None:
        learned = _learned_duplicate_model(ctx)
    if learned is not None:
        weights = dict(learned.duplicate_weights)
        threshold = learned.duplicate_threshold
    resolved_threshold = (
        DEFAULT_DUPLICATE_THRESHOLDS["person"] if threshold is None else threshold
    )
    where_expr = "surname == Env.SURNAME" if surname else None
    env = {"SURNAME": surname} if surname else None
    raw_items, has_more = await _query_duplicate_records(
        ctx,
        "person",
        scan_limit,
        where_expr=where_expr,
        env=env,
    )
    people = [
        {
            "handle": item.get("handle"),
            "gramps_id": item.get("gramps_id"),
            "given_name": item.get("primary_name.first_name"),
            "surname": item.get("primary_name.surname_list[0].surname"),
            "birth_year": _year((item.get("birth.date") or {}).get("year")),
            "death_year": _year((item.get("death.date") or {}).get("year")),
            "birth_place": item.get("birth.place.title"),
        }
        for item in raw_items
    ]
    blocked = _blocked_candidate_pairs(
        "person", people, resolved_threshold, weights=weights
    )
    candidates = []
    examined_pairs = 0
    required = resolved_threshold - 0.00005
    for code in sorted(blocked):
        left_index, right_index = divmod(code, len(people))
        left = people[left_index]
        right = people[right_index]
        if (
            _pair_upper_bound("person", left, right, weights=weights)
            < required
        ):
            continue
        examined_pairs += 1
        score = _duplicate_score(left, right, weights=weights)
        if score >= resolved_threshold:
            candidates.append(
                {
                    "score": score,
                    "left": left,
                    "right": right,
                }
            )
    candidates.sort(key=lambda item: cast(float, item["score"]), reverse=True)
    return {
        "threshold": resolved_threshold,
        "weights_applied": bool(weights),
        "learned": learned is not None,
        "examined": len(people),
        "examined_pairs": examined_pairs,
        "candidate_pairs": len(blocked),
        "scan_limit": scan_limit,
        "has_more": has_more,
        "candidates": candidates[:limit],
    }


async def gramps_find_uncited_records(
    ctx: Context,
    object_type: Literal["person", "family", "event", "place"],
    limit: Annotated[int, Field(ge=1, le=200)] = 100,
) -> dict[str, Any]:
    """List records that have no citations."""

    path = {
        "person": "people",
        "family": "families",
        "event": "events",
        "place": "places",
    }[object_type]
    selects = {
        "person": [
            "handle",
            "gramps_id",
            "primary_name.first_name",
            "primary_name.surname_list[0].surname",
        ],
        "family": ["handle", "gramps_id"],
        "event": ["handle", "gramps_id", "type", "date", "description"],
        "place": ["handle", "gramps_id", "name.value"],
    }
    body = {
        "where_expr": "len(citations) == 0",
        "select": selects[object_type],
        "limit": limit,
        "count": True,
    }
    payload = await client(ctx).post_json(f"/api/{path}/query/", json=body)
    items = payload.get("items", [])
    return {
        "object_type": object_type,
        "count": len(items),
        "has_more": bool(payload.get("next_after")),
        "items": items,
    }


async def gramps_find_broken_media(
    ctx: Context,
    page: Annotated[int, Field(ge=1, le=10000)] = 1,
    pagesize: Annotated[int, Field(ge=1, le=100)] = 50,
) -> dict[str, Any]:
    """List media records whose files are missing from storage."""

    payload = await client(ctx).get_list(
        "/api/media/",
        params={
            "filemissing": "true",
            "page": page,
            "pagesize": pagesize,
            "strip": "true",
        },
    )
    return {"object_type": "media", **pagination(page, pagesize, payload)}


async def wait_for_task(
    ctx: Context,
    task_id: str,
    *,
    timeout: float = 120.0,
    poll_interval: float = 2.0,
) -> dict[str, Any]:
    """Poll a background task until it reaches a terminal state."""

    import asyncio
    import time

    started = time.monotonic()
    gramps = client(ctx)
    while True:
        payload = await gramps.get_json(f"/api/tasks/{task_id}", use_cache=False)
        state = str(payload.get("state") or payload.get("status") or "").upper()
        if state in {"SUCCESS", "SUCCEEDED"}:
            await gramps.cache_clear()
            return payload
        if state in {"FAILURE", "FAILED", "LOST"}:
            await gramps.cache_clear()
            info = payload.get("info") or payload.get("result") or state
            raise ToolError(f"Task {task_id} failed: {info}")
        elapsed = time.monotonic() - started
        if elapsed >= timeout:
            raise ToolError(
                f"Task {task_id} did not finish within {timeout:.0f} seconds "
                f"(state: {state or 'unknown'})."
            )
        await ctx.report_progress(
            min(elapsed, timeout),
            timeout,
            f"Waiting for task {task_id} ({state or 'pending'})",
        )
        await asyncio.sleep(min(poll_interval, max(timeout - elapsed, 0.1)))


async def gramps_wait_for_task(
    ctx: Context,
    task_id: Annotated[
        str,
        Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9-]+$"),
    ],
    timeout: Annotated[float, Field(ge=1, le=600)] = 120,
    poll_interval: Annotated[float, Field(ge=0.2, le=30)] = 2,
) -> dict[str, Any]:
    """Wait for a background task and return its final result."""

    return {
        "task": await wait_for_task(
            ctx, task_id, timeout=timeout, poll_interval=poll_interval
        )
    }


async def gramps_get_data_quality_report(
    ctx: Context,
    options: dict[str, Any] | None = None,
    timeout: Annotated[float, Field(ge=1, le=600)] = 120,
    poll_interval: Annotated[float, Field(ge=0.2, le=30)] = 2,
) -> dict[str, Any]:
    """Run Gramps' verification checks and return parsed findings."""

    allowed = {
        "oldage",
        "hwdif",
        "cspace",
        "cbspan",
        "yngmar",
        "oldmar",
        "oldmom",
        "yngmom",
        "yngdad",
        "olddad",
        "wedder",
        "mxchildmom",
        "mxchilddad",
        "lngwdw",
        "oldunm",
        "estimate_age",
        "invdate",
        "locale",
    }
    unknown = set(options or {}) - allowed
    if unknown:
        raise ToolError(f"Unknown verification options: {', '.join(sorted(unknown))}")
    params: dict[str, Any] = {}
    for key, value in (options or {}).items():
        if isinstance(value, bool):
            params[key] = "true" if value else "false"
        else:
            params[key] = value
    payload = await client(ctx).post_json("/api/trees/-/verify", params=params)
    task = payload.get("task") if isinstance(payload, dict) else None
    if not task or not task.get("id"):
        return {"result": payload}
    finished = await wait_for_task(
        ctx, task["id"], timeout=timeout, poll_interval=poll_interval
    )
    raw = finished.get("info") or finished.get("result") or "[]"
    try:
        findings = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        findings = []
    if not isinstance(findings, list):
        findings = []
    counts: dict[str, int] = {}
    for finding in findings:
        severity = str(finding.get("severity", "unknown"))
        counts[severity] = counts.get(severity, 0) + 1
    return {
        "task_id": task["id"],
        "counts": counts,
        "findings": findings,
    }


def media_checksum_duplicate_groups(
    records: Any,
    *,
    root: Any = None,
    verify: bool = False,
    algorithm: str | None = None,
    max_files: int = 10_000,
) -> list[dict[str, Any]]:
    """Return checksum/path duplicate-media groups for review.

    This is the quality-module entry point for the WS9b duplicate detector;
    it never merges or deletes media.
    """

    from .media_sync import find_duplicate_media

    return [
        group.to_dict()
        for group in find_duplicate_media(
            records,
            root=root,
            verify=verify,
            algorithm=algorithm,
            max_files=max_files,
        )
    ]


QUALITY_TOOLS = [
    gramps_find_duplicate_people,
    gramps_find_duplicate_candidates,
    gramps_find_uncited_records,
    gramps_find_broken_media,
    gramps_wait_for_task,
    gramps_get_data_quality_report,
]

QUALITY_TITLES = {
    "gramps_find_duplicate_people": "Find duplicate people",
    "gramps_find_duplicate_candidates": "Find duplicate candidates",
    "gramps_find_uncited_records": "Find uncited records",
    "gramps_find_broken_media": "Find broken media",
    "gramps_wait_for_task": "Wait for a background task",
    "gramps_get_data_quality_report": "Get a data quality report",
}


def register_quality_tools(mcp: Any) -> None:
    from .privacy_mode import privacy_guard
    from .shared import READ_ONLY

    for func in QUALITY_TOOLS:
        mcp.tool(
            name=func.__name__,
            title=QUALITY_TITLES[func.__name__],
            description=func.__doc__,
            annotations=READ_ONLY,
        )(tool_errors(privacy_guard(func)))

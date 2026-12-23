from __future__ import annotations

import re
import unicodedata
from datetime import date as date_class, datetime, timezone
from functools import wraps
from typing import Annotated, Any, Iterable, Literal, Sequence
from urllib.parse import quote

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .privacy import current_privacy_cache, privacy_cache_scope
from .research_log import MARKER, parse_entry
from .shared import OBJECT_PATHS, Handle, client

EvidenceObjectType = Literal["person", "family", "event", "place"]
ResearchLogObjectType = Literal[
    "person",
    "family",
    "event",
    "place",
    "source",
    "citation",
    "media",
    "repository",
]

BATCH_SIZE = 50
MAX_EVENTS = 200
MAX_FAMILIES = 100
MAX_NOTES = 500
MAX_MEDIA = 100
MAX_PLACES = 200
MAX_SOURCES = 200
MAX_GAPS = 200

CONFIDENCE_LABELS = {
    0: "Very Low",
    1: "Low",
    2: "Normal",
    3: "High",
    4: "Very High",
}
GENDER_LABELS = {0: "female", 1: "male", 2: "unknown", 3: "other"}

PERSON_CONFLICT_TYPES = {
    "birth",
    "death",
    "baptism",
    "christening",
    "burial",
    "cremation",
}
FAMILY_CONFLICT_TYPES = {"marriage", "divorce", "annulment"}


def _dedupe(values: Iterable[Any]) -> list[Any]:
    seen: set[Any] = set()
    result: list[Any] = []
    for value in values:
        if value is None or value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


def _strings(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    return [value for value in values if isinstance(value, str) and value]


def _ref_handles(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    return [
        item["ref"]
        for item in values
        if isinstance(item, dict)
        and isinstance(item.get("ref"), str)
        and item.get("ref")
    ]


def _chunks(values: list[Any], size: int = BATCH_SIZE) -> Iterable[list[Any]]:
    for index in range(0, len(values), size):
        yield values[index : index + size]


def _is_thin_record(record: dict[str, Any]) -> bool:
    """Return whether a list row is only an identity/privacy projection."""

    return set(record).issubset({"handle", "gramps_id", "private", "_class"})


def _budget_spend(budget: Any | None, amount: int = 1) -> bool:
    """Spend privacy lookup budget when one is attached."""

    return budget is None or bool(budget.spend(amount))


async def _budgeted_await(budget: Any | None, awaitable: Any) -> Any:
    """Await an evidence fetch within the privacy deadline."""

    if budget is None:
        return await awaitable
    from .privacy_mode import _await_with_budget

    return await _await_with_budget(budget, awaitable)


class FetchBatcher:
    """Batch object reads for one evidence/privacy operation.

    List endpoints are queried with ``handles=`` in chunks of 100. Handles
    absent from a list response are retried with individual GETs through
    ``get_many_json`` (which deduplicates them), and successful records are
    memoized for the lifetime of the batcher so overlapping bundles do not
    refetch the same object.
    """

    def __init__(
        self,
        ctx: Context,
        *,
        use_cache: bool = True,
        budget: Any | None = None,
    ) -> None:
        self.ctx = ctx
        self.use_cache = use_cache
        self.budget = budget
        self.raw: dict[str, dict[str, dict[str, Any]]] = {}
        self._keyed: dict[tuple[str, tuple[str, ...]], dict[str, dict[str, Any]]] = {}
        self._missing: dict[tuple[str, tuple[str, ...]], set[str]] = {}
        self._shared = current_privacy_cache()

    def records(self, object_type: str) -> dict[str, dict[str, Any]]:
        return self.raw.setdefault(object_type, {})

    async def fetch(
        self,
        object_type: str,
        handles: Iterable[Any],
        cap: int,
        *,
        keys: Sequence[str] | None = None,
    ) -> tuple[list[dict[str, Any]], bool, list[str]]:
        """Return records, truncation/incompleteness, and missing handles."""

        ordered = _dedupe(
            handle for handle in handles if isinstance(handle, str) and handle
        )
        truncated = len(ordered) > cap
        requested = ordered[:cap]
        key_tuple = tuple(keys or ())
        cache_key = (object_type, key_tuple)
        cache = (
            self.records(object_type)
            if not key_tuple
            else self._keyed.setdefault(cache_key, {})
        )
        shared = self._shared
        shared_records = (
            shared.records.setdefault(object_type, {})
            if shared is not None and not key_tuple
            else None
        )
        if shared_records is not None:
            for handle in requested:
                if handle in shared_records and handle not in cache:
                    cache[handle] = shared_records[handle]
        known_missing = self._missing.setdefault(cache_key, set())
        if shared is not None and not key_tuple:
            known_missing.update(shared.missing_records.get(object_type, set()))
        pending = [
            handle
            for handle in requested
            if handle not in cache and handle not in known_missing
        ]
        for chunk in _chunks(pending, 100):
            if not _budget_spend(self.budget):
                truncated = True
                break
            await self._fetch_chunk(object_type, chunk, key_tuple, cache)
            known_missing.update(handle for handle in chunk if handle not in cache)
        if shared_records is not None and shared is not None:
            for handle in requested:
                if handle in cache:
                    shared_records[handle] = cache[handle]
            shared.missing_records.setdefault(object_type, set()).update(known_missing)
        items = [cache[handle] for handle in requested if handle in cache]
        missing = [handle for handle in requested if handle not in cache]
        return items, truncated or bool(missing), missing

    async def _fetch_chunk(
        self,
        object_type: str,
        chunk: list[str],
        keys: tuple[str, ...],
        cache: dict[str, dict[str, Any]],
    ) -> None:
        if not chunk:
            return
        params: dict[str, Any] = {
            "handles": ",".join(chunk),
            "page": 1,
            "pagesize": len(chunk),
            "strip": "true",
        }
        if keys:
            params["keys"] = ",".join(keys)
        batch: list[Any] | None = None
        try:
            try:
                payload = await _budgeted_await(
                    self.budget,
                    client(self.ctx).get_list(
                        f"/api/{OBJECT_PATHS[object_type]}/",
                        params=params,
                        use_cache=self.use_cache,
                    ),
                )
            except TypeError:
                payload = await _budgeted_await(
                    self.budget,
                    client(self.ctx).get_list(
                        f"/api/{OBJECT_PATHS[object_type]}/",
                        params=params,
                    ),
                )
            raw_items = payload.get("items")
            batch = raw_items if isinstance(raw_items, list) else []
        except Exception:
            batch = None
        returned: set[str] = set()
        if batch is not None:
            for item in batch:
                if not isinstance(item, dict):
                    continue
                handle = item.get("handle")
                if isinstance(handle, str) and handle:
                    if not keys and _is_thin_record(item):
                        # Some API-compatible servers return only the
                        # requested handle/private projection for list calls
                        # even when no ``keys`` were requested. Treat those
                        # as absent so the full record is fetched directly.
                        continue
                    cache[handle] = item
                    returned.add(handle)
        absent = [handle for handle in chunk if handle not in returned]
        if not absent:
            return
        requests = [
            (
                f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}",
                {
                    "strip": "true",
                    **({"keys": ",".join(keys)} if keys else {}),
                },
            )
            for handle in absent
        ]
        results: list[Any] = []
        if not _budget_spend(self.budget, len(absent)):
            return
        if hasattr(client(self.ctx), "get_many_json"):
            try:
                try:
                    results = await _budgeted_await(
                        self.budget,
                        client(self.ctx).get_many_json(
                            requests, use_cache=self.use_cache
                        ),
                    )
                except TypeError:
                    results = await _budgeted_await(
                        self.budget,
                        client(self.ctx).get_many_json(requests),
                    )
            except Exception:
                results = []
        else:  # pragma: no cover - compatibility with minimal test doubles
            for path, request_params in requests:
                if not _budget_spend(self.budget):
                    break
                try:
                    try:
                        data = await _budgeted_await(
                            self.budget,
                            client(self.ctx).get_json(
                                path,
                                params=request_params,
                                use_cache=self.use_cache,
                            ),
                        )
                    except TypeError:
                        data = await _budgeted_await(
                            self.budget,
                            client(self.ctx).get_json(
                                path, params=request_params
                            ),
                        )
                    results.append(type("Result", (), {"ok": True, "data": data})())
                except Exception:
                    results.append(type("Result", (), {"ok": False, "data": None})())
        for handle, result in zip(absent, results):
            if not getattr(result, "ok", False):
                continue
            item = getattr(result, "data", None)
            if isinstance(item, dict):
                cache[handle] = item

    def merge_raw(self, target: dict[str, dict[str, dict[str, Any]]]) -> None:
        for object_type, records in self.raw.items():
            target.setdefault(object_type, {}).update(records)


def _is_latin_combining_mark(char: str) -> bool:
    codepoint = ord(char)
    return (
        0x0300 <= codepoint <= 0x036F
        or 0x1AB0 <= codepoint <= 0x1AFF
        or 0x1DC0 <= codepoint <= 0x1DFF
        or 0x20D0 <= codepoint <= 0x20FF
        or 0xFE20 <= codepoint <= 0xFE2F
    )


def _norm(value: Any) -> str:
    """Normalize text for comparison without discarding non-Latin scripts.

    Accented Latin characters are folded to their base letter (``München``
    matches ``munchen``) while letters and combining marks from other
    scripts are preserved, so Devanagari, Japanese, Cyrillic, Greek, CJK,
    and other names remain comparable without being conflated.
    """

    if not isinstance(value, str):
        return ""
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    chars: list[str] = []
    latin_base = False
    for char in decomposed:
        category = unicodedata.category(char)
        if category.startswith("M"):
            # Fold accents only for Latin text. Combining marks are
            # meaningful in Devanagari, Japanese, Cyrillic, and other
            # scripts, so preserve them there.
            if not (latin_base and _is_latin_combining_mark(char)):
                chars.append(char)
            continue
        if char.isalnum():
            chars.append(char)
            latin_base = (char.isascii() and char.isalpha()) or unicodedata.name(
                char, ""
            ).startswith("LATIN")
        else:
            chars.append(" ")
            latin_base = False
    return " ".join("".join(chars).split())


def _confidence_label(value: Any) -> str | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return CONFIDENCE_LABELS.get(value)
    return None


def _name_display(name: dict[str, Any] | None) -> str:
    if not isinstance(name, dict):
        return ""
    parts: list[str] = []
    if name.get("first_name"):
        parts.append(str(name["first_name"]))
    for surname in name.get("surname_list") or []:
        if not isinstance(surname, dict):
            continue
        bits = [
            str(surname.get(key))
            for key in ("prefix", "surname", "connector")
            if surname.get(key)
        ]
        if bits:
            parts.append(" ".join(bits))
    if name.get("suffix"):
        parts.append(str(name["suffix"]))
    return " ".join(part for part in parts if part).strip()


def _address_display(address: dict[str, Any]) -> str:
    return ", ".join(
        str(address.get(key))
        for key in (
            "street",
            "locality",
            "city",
            "county",
            "state",
            "postal",
            "country",
        )
        if address.get(key)
    )


def _place_label(place: dict[str, Any] | None) -> str:
    if not isinstance(place, dict):
        return ""
    if place.get("title"):
        return str(place["title"])
    name = place.get("name")
    if isinstance(name, dict) and name.get("value"):
        return str(name["value"])
    if isinstance(name, str):
        return name
    return str(place.get("handle") or "")


def _note_text(note: dict[str, Any]) -> str:
    text = note.get("text")
    if isinstance(text, dict):
        text = text.get("string")
    return text if isinstance(text, str) else ""


DATE_MOD_NONE = 0
DATE_MOD_BEFORE = 1
DATE_MOD_AFTER = 2
DATE_MOD_ABOUT = 3
DATE_MOD_RANGE = 4
DATE_MOD_SPAN = 5
DATE_MOD_TEXTONLY = 6
DATE_MOD_FROM = 7
DATE_MOD_TO = 8

DATE_QUAL_NORMAL = 0
DATE_QUAL_ESTIMATED = 1
DATE_QUAL_CALCULATED = 2

CALENDAR_GREGORIAN = 0
CALENDAR_JULIAN = 1

# Gramps' default behavior.* date ranges, in years.
DATE_ABOUT_RANGE_YEARS = 50
DATE_BEFORE_RANGE_YEARS = 50
DATE_AFTER_RANGE_YEARS = 50

_MIN_ORDINAL = date_class.min.toordinal()
_MAX_ORDINAL = date_class.max.toordinal()

_MONTH_NAMES = {
    "jan": 1,
    "january": 1,
    "januar": 1,
    "janvier": 1,
    "feb": 2,
    "february": 2,
    "februar": 2,
    "fev": 2,
    "fevrier": 2,
    "mar": 3,
    "march": 3,
    "mars": 3,
    "marz": 3,
    "maerz": 3,
    "mrz": 3,
    "apr": 4,
    "april": 4,
    "avril": 4,
    "avr": 4,
    "may": 5,
    "mai": 5,
    "jun": 6,
    "june": 6,
    "juni": 6,
    "juin": 6,
    "jul": 7,
    "july": 7,
    "juli": 7,
    "juil": 7,
    "juillet": 7,
    "aug": 8,
    "august": 8,
    "augustus": 8,
    "aout": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "septembre": 9,
    "oct": 10,
    "october": 10,
    "oktober": 10,
    "octobre": 10,
    "nov": 11,
    "november": 11,
    "novembre": 11,
    "dec": 12,
    "december": 12,
    "decembre": 12,
    "dezember": 12,
}


def _date_parts(date: dict[str, Any]) -> list[int] | None:
    values = date.get("dateval")
    if not isinstance(values, list) or len(values) < 4:
        return None
    parts: list[int] = []
    for value in values[:8]:
        if isinstance(value, bool):
            parts.append(int(value))
        elif isinstance(value, int):
            parts.append(value)
        else:
            parts.append(0)
    return parts


def _julian_to_ordinal(year: int, month: int, day: int) -> int | None:
    """Convert a Julian-calendar date to a Gregorian ordinal."""

    try:
        a = (14 - month) // 12
        y = year + 4800 - a
        m = month + 12 * a - 3
        jdn = day + (153 * m + 2) // 5 + 365 * y + y // 4 - 32083
        # JDN to Gregorian calendar conversion.
        a = jdn + 32044
        b = (4 * a + 3) // 146097
        c = a - (146097 * b) // 4
        d = (4 * c + 3) // 1461
        e = c - (1461 * d) // 4
        m = (5 * e + 2) // 153
        greg_day = e - (153 * m + 2) // 5 + 1
        greg_month = m + 3 - 12 * (m // 10)
        greg_year = 100 * b + d - 4800 + m // 10
        return date_class(greg_year, greg_month, greg_day).toordinal()
    except (ValueError, OverflowError):
        return None


def _calendar_to_ordinal(year: int, month: int, day: int, calendar: int) -> int | None:
    if year < 1 or year > 9999:
        return None
    if calendar == CALENDAR_GREGORIAN:
        try:
            return date_class(year, month, day).toordinal()
        except ValueError:
            return None
    if calendar == CALENDAR_JULIAN:
        return _julian_to_ordinal(year, month, day)
    # Hebrew, French Republican, Persian, Islamic, and Swedish dates need
    # their own calendar conversion. Treat them as unknown instead of
    # silently comparing them as Gregorian dates.
    return None


def _component_bounds(
    day: int,
    month: int,
    year: int,
    calendar: int = CALENDAR_GREGORIAN,
    slash: bool = False,
) -> tuple[int, int] | None:
    """Return a half-open ``[start, end)`` ordinal interval for a date part."""

    if year <= 0:
        return None
    start_month = month if month > 0 else 1
    start_day = day if month > 0 and day > 0 else 1
    start = _calendar_to_ordinal(year, start_month, start_day, calendar)
    if start is None:
        return None
    if month <= 0:
        # Gramps treats a slash year as a single year for interval
        # purposes; do not expand it into a two-year span.
        end = _calendar_to_ordinal(year + 1, 1, 1, calendar)
    elif day <= 0:
        if month == 12:
            end = _calendar_to_ordinal(year + 1, 1, 1, calendar)
        else:
            end = _calendar_to_ordinal(year, month + 1, 1, calendar)
    else:
        end = start + 1
    if end is None:
        return None
    return (start, end)


def _shift_years(ordinal: int, years: int) -> int:
    value = min(max(ordinal, _MIN_ORDINAL), _MAX_ORDINAL)
    current = date_class.fromordinal(value)
    target_year = current.year + years
    if target_year < 1:
        return _MIN_ORDINAL
    if target_year > 9999:
        return _MAX_ORDINAL
    try:
        return current.replace(year=target_year).toordinal()
    except ValueError:
        # 29 February in a non-leap target year.
        return current.replace(year=target_year, day=28).toordinal()


def _parse_year_token(token: str) -> int | None:
    if not re.fullmatch(r"\d{4}", token):
        return None
    year = int(token)
    return year if 1 <= year <= 9999 else None


def _validated_component(
    day: int, month: int, year: int
) -> tuple[int, int, int] | None:
    if year <= 0:
        return None
    if month == 0:
        if day != 0:
            return None
    elif not 1 <= month <= 12:
        return None
    elif day != 0 and not 1 <= day <= 31:
        return None
    if day and month:
        if _calendar_to_ordinal(year, month, day, CALENDAR_GREGORIAN) is None:
            return None
    return (day, month, year)


def _parse_text_component(value: str) -> tuple[int, int, int] | None:
    """Parse one textual date component into ``(day, month, year)``.

    Numeric dates are only accepted in ISO ``YYYY-MM-DD``/``YYYY-MM``
    form. Other all-numeric forms are ambiguous (day/month order) and
    return ``None``; month-name forms are accepted.
    """

    raw = value.strip().strip(" \t,;.")
    raw = re.sub(r"(?i)^on\s+", "", raw).strip()
    if not raw:
        return None
    iso = re.fullmatch(r"(\d{4})-(\d{1,2})(?:-(\d{1,2}))?", raw)
    if iso is not None:
        return _validated_component(
            int(iso.group(3) or 0), int(iso.group(2)), int(iso.group(1))
        )
    if re.fullmatch(r"\d{4}", raw):
        return _validated_component(0, 0, int(raw))

    tokens = _norm(raw).split()
    if tokens and tokens[0] == "on":
        tokens = tokens[1:]
    if len(tokens) == 2:
        if tokens[0] in _MONTH_NAMES and re.fullmatch(r"\d{4}", tokens[1]):
            return _validated_component(0, _MONTH_NAMES[tokens[0]], int(tokens[1]))
        if tokens[1] in _MONTH_NAMES and re.fullmatch(r"\d{4}", tokens[0]):
            return _validated_component(0, _MONTH_NAMES[tokens[1]], int(tokens[0]))
        return None
    if len(tokens) == 3:
        if tokens[1] in _MONTH_NAMES:
            if re.fullmatch(r"\d{4}", tokens[0]) and re.fullmatch(
                r"\d{1,2}", tokens[2]
            ):
                return _validated_component(
                    int(tokens[2]), _MONTH_NAMES[tokens[1]], int(tokens[0])
                )
            if re.fullmatch(r"\d{1,2}", tokens[0]) and re.fullmatch(
                r"\d{4}", tokens[2]
            ):
                return _validated_component(
                    int(tokens[0]), _MONTH_NAMES[tokens[1]], int(tokens[2])
                )
            return None
        if tokens[0] in _MONTH_NAMES:
            if re.fullmatch(r"\d{1,2}", tokens[1]) and re.fullmatch(
                r"\d{4}", tokens[2]
            ):
                return _validated_component(
                    int(tokens[1]), _MONTH_NAMES[tokens[0]], int(tokens[2])
                )
            return None
        return None
    return None


def _text_date_dict(
    first: tuple[int, int, int],
    *,
    modifier: int = DATE_MOD_NONE,
    quality: int = DATE_QUAL_NORMAL,
    second: tuple[int, int, int] | None = None,
    text: str,
) -> dict[str, Any]:
    dateval = [first[0], first[1], first[2], False]
    if second is not None:
        dateval.extend([second[0], second[1], second[2], False])
    return {
        "_class": "Date",
        "calendar": CALENDAR_GREGORIAN,
        "modifier": modifier,
        "quality": quality,
        "dateval": dateval,
        "text": text,
    }


_QUALITY_PREFIX = re.compile(
    r"^\s*(est(?:imated)?|calc(?:ulated)?)\b\.?\s*", re.IGNORECASE
)
_BETWEEN_RE = re.compile(
    r"^\s*(?:between|bet|btwn)\b\.?\s+(.+?)\s+(?:and|&)\s+(.+?)\s*$",
    re.IGNORECASE,
)
_FROM_TO_RE = re.compile(
    r"^\s*from\b\.?\s+(.+?)\s+(?:to|until|till)\b\.?\s+(.+?)\s*$",
    re.IGNORECASE,
)
_FROM_RE = re.compile(r"^\s*from\b\.?\s+(.+?)\s*$", re.IGNORECASE)
_TO_RE = re.compile(r"^\s*to\b\.?\s+(.+?)\s*$", re.IGNORECASE)
_ABOUT_RE = re.compile(
    r"^\s*(about|abt|circa|cir|ca|c|around)\b\.?\s+(.+?)\s*$",
    re.IGNORECASE,
)
_BEFORE_RE = re.compile(
    r"^\s*(before|bef|prior(?:\s+to)?)\b\.?\s+(.+?)\s*$", re.IGNORECASE
)
_AFTER_RE = re.compile(r"^\s*(after|aft)\b\.?\s+(.+?)\s*$", re.IGNORECASE)
_YEAR_RANGE_RE = re.compile(r"^\s*(\d{4})\s*[-–/]\s*(\d{4})\s*$")


def _parse_text_date(value: Any) -> dict[str, Any] | None:
    """Parse common Gramps textual date forms.

    Unrecognized free-form text returns ``None`` so callers can treat the
    value as unknown rather than guessing a year. All-numeric dates must
    use ISO ``YYYY-MM-DD``/``YYYY-MM`` form; ambiguous numeric orderings
    are rejected.
    """

    if not isinstance(value, str):
        return None
    original = value
    raw = value.strip()
    if not raw:
        return None

    quality = DATE_QUAL_NORMAL
    quality_match = _QUALITY_PREFIX.match(raw)
    if quality_match is not None:
        quality = (
            DATE_QUAL_ESTIMATED
            if quality_match.group(1).casefold().startswith("est")
            else DATE_QUAL_CALCULATED
        )
        raw = raw[quality_match.end() :]
        if not raw:
            return None

    between = _BETWEEN_RE.match(raw)
    if between is not None:
        first = _parse_text_component(between.group(1))
        second = _parse_text_component(between.group(2))
        if first is None or second is None:
            return None
        return _text_date_dict(
            first,
            second=second,
            modifier=DATE_MOD_RANGE,
            quality=quality,
            text=original,
        )

    from_to = _FROM_TO_RE.match(raw)
    if from_to is not None:
        first = _parse_text_component(from_to.group(1))
        second = _parse_text_component(from_to.group(2))
        if first is None or second is None:
            return None
        return _text_date_dict(
            first,
            second=second,
            modifier=DATE_MOD_SPAN,
            quality=quality,
            text=original,
        )

    from_match = _FROM_RE.match(raw)
    if from_match is not None:
        first = _parse_text_component(from_match.group(1))
        if first is None:
            return None
        return _text_date_dict(
            first, modifier=DATE_MOD_FROM, quality=quality, text=original
        )

    to_match = _TO_RE.match(raw)
    if to_match is not None:
        first = _parse_text_component(to_match.group(1))
        if first is None:
            return None
        return _text_date_dict(
            first, modifier=DATE_MOD_TO, quality=quality, text=original
        )

    modifier = DATE_MOD_NONE
    modifier_match = (
        _ABOUT_RE.match(raw) or _BEFORE_RE.match(raw) or _AFTER_RE.match(raw)
    )
    if modifier_match is not None:
        keyword = modifier_match.group(1).casefold()
        if keyword in {"about", "abt", "circa", "cir", "ca", "c", "around"}:
            modifier = DATE_MOD_ABOUT
        elif keyword in {"after", "aft"}:
            modifier = DATE_MOD_AFTER
        else:
            modifier = DATE_MOD_BEFORE
        raw = modifier_match.group(2)

    year_range = _YEAR_RANGE_RE.match(raw)
    if year_range is not None:
        first_year = _parse_year_token(year_range.group(1))
        second_year = _parse_year_token(year_range.group(2))
        if first_year and second_year:
            return _text_date_dict(
                (0, 0, first_year),
                second=(0, 0, second_year),
                modifier=DATE_MOD_RANGE,
                quality=quality,
                text=original,
            )
        return None

    component = _parse_text_component(raw)
    if component is None:
        return None
    return _text_date_dict(component, modifier=modifier, quality=quality, text=original)


def _date_interval(date: dict[str, Any] | None) -> tuple[int, int] | None:
    """Return a half-open real-calendar interval for a Gramps date.

    ``None`` means the date is unknown/unparseable; callers must not infer
    compatibility from a bare year in free-form text.
    """

    if not isinstance(date, dict):
        return None
    modifier = date.get("modifier")
    if not isinstance(modifier, int) or isinstance(modifier, bool):
        modifier = DATE_MOD_NONE
    quality = date.get("quality")
    if not isinstance(quality, int) or isinstance(quality, bool):
        quality = DATE_QUAL_NORMAL
    calendar = date.get("calendar")
    if not isinstance(calendar, int) or isinstance(calendar, bool):
        calendar = CALENDAR_GREGORIAN

    if modifier == DATE_MOD_TEXTONLY:
        parsed = _parse_text_date(date.get("text"))
        if parsed is None:
            return None
        return _date_interval(parsed)

    parts = _date_parts(date)
    first: tuple[int, int] | None = None
    if parts is not None and parts[2] > 0:
        first = _component_bounds(
            parts[0],
            parts[1],
            parts[2],
            calendar,
            bool(parts[3]) if len(parts) > 3 else False,
        )
        if first is None:
            return None
    else:
        text = date.get("text")
        if isinstance(text, str) and text.strip():
            parsed = _parse_text_date(text)
            if parsed is not None:
                return _date_interval(parsed)
        year = date.get("year")
        if isinstance(year, int) and not isinstance(year, bool) and year > 0:
            first = _component_bounds(0, 0, year, calendar)
        else:
            sortval = date.get("sortval")
            if (
                isinstance(sortval, int)
                and not isinstance(sortval, bool)
                and sortval > 0
            ):
                digits = str(sortval)
                if len(digits) == 8:
                    first = _component_bounds(
                        int(digits[6:8]),
                        int(digits[4:6]),
                        int(digits[:4]),
                        calendar,
                    )
            if first is None:
                return None

    if first is None:
        return None
    start, end = first
    if modifier in {DATE_MOD_RANGE, DATE_MOD_SPAN}:
        second = None
        if parts is not None and len(parts) >= 8 and parts[6] > 0:
            second = _component_bounds(
                parts[4],
                parts[5],
                parts[6],
                calendar,
                bool(parts[7]),
            )
            if second is None:
                return None
            start, end = min(start, second[0]), max(end, second[1])
        # A compound modifier with no second date behaves like the first
        # date alone in Gramps.
        if quality == DATE_QUAL_ESTIMATED:
            return (
                _shift_years(start, -DATE_ABOUT_RANGE_YEARS),
                _shift_years(end - 1, DATE_ABOUT_RANGE_YEARS) + 1,
            )
        return (start, end)
    if modifier == DATE_MOD_BEFORE:
        # Gramps: the day before the date, then a configurable 50-year
        # look-back window. ``end`` is already exclusive.
        stop = start - 1
        return (_shift_years(stop, -DATE_BEFORE_RANGE_YEARS), stop + 1)
    if modifier == DATE_MOD_TO:
        # ``to 1900`` includes the whole target date and looks back 50
        # years from its last day.
        stop = end - 1
        return (_shift_years(stop, -DATE_BEFORE_RANGE_YEARS), stop + 1)
    if modifier in {DATE_MOD_AFTER, DATE_MOD_FROM}:
        start = end if modifier == DATE_MOD_AFTER else start
        stop = _shift_years(start, DATE_AFTER_RANGE_YEARS)
        return (start, stop + 1)
    if modifier == DATE_MOD_ABOUT or quality == DATE_QUAL_ESTIMATED:
        return (
            _shift_years(start, -DATE_ABOUT_RANGE_YEARS),
            _shift_years(end - 1, DATE_ABOUT_RANGE_YEARS) + 1,
        )
    return (start, end)


def _is_full_date(date: dict[str, Any] | None) -> bool:
    if not isinstance(date, dict):
        return False
    modifier = date.get("modifier")
    if modifier == DATE_MOD_TEXTONLY:
        return _is_full_date(_parse_text_date(date.get("text")))
    parts = _date_parts(date)
    if parts is None or len(parts) >= 8:
        return False
    return parts[0] > 0 and parts[1] > 0 and parts[2] > 0


def _date_ordinal(date: dict[str, Any] | None) -> int | None:
    interval = _date_interval(date)
    if interval is None or interval[1] - interval[0] != 1:
        return None
    return interval[0]


def _date_year(date: dict[str, Any] | None) -> int | None:
    if not isinstance(date, dict):
        return None
    parts = _date_parts(date)
    if parts is not None and parts[2] > 0:
        return parts[2]
    year = date.get("year")
    if isinstance(year, int) and not isinstance(year, bool) and year > 0:
        return year
    parsed = _parse_text_date(date.get("text"))
    if parsed is not None:
        return _date_year(parsed)
    return None


def _format_date_parts(day: int, month: int, year: int) -> str:
    if year <= 0:
        return ""
    if month <= 0:
        return f"{year:04d}"
    if day <= 0:
        return f"{year:04d}-{month:02d}"
    return f"{year:04d}-{month:02d}-{day:02d}"


def _date_display(date: dict[str, Any] | None) -> str:
    if not isinstance(date, dict):
        return ""
    text = date.get("text")
    if isinstance(text, str) and text.strip():
        return text.strip()
    parts = _date_parts(date)
    if parts is not None:
        first = _format_date_parts(parts[0], parts[1], parts[2])
        if len(parts) >= 8:
            second = _format_date_parts(parts[4], parts[5], parts[6])
            if first and second:
                return f"{first}/{second}"
        if first:
            return first
    year = date.get("year")
    if isinstance(year, int) and year > 0:
        return f"{year:04d}"
    return ""


def _date_present(date: dict[str, Any] | None) -> bool:
    return bool(_date_display(date))


def _dates_compatible(
    left: dict[str, Any] | None,
    right: dict[str, Any] | None,
    tolerance_days: int,
) -> bool | None:
    """Return True/False for known dates and ``None`` when either is unknown."""

    left_interval = _date_interval(left)
    right_interval = _date_interval(right)
    if left_interval is None or right_interval is None:
        return None
    left_exact = left_interval[1] - left_interval[0] == 1
    right_exact = right_interval[1] - right_interval[0] == 1
    if left_exact and right_exact:
        return abs(left_interval[0] - right_interval[0]) <= tolerance_days
    return max(left_interval[0], right_interval[0]) < min(
        left_interval[1], right_interval[1]
    )


def _coordinate(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _place_name_value(place: dict[str, Any]) -> str:
    name = place.get("name")
    if isinstance(name, dict):
        return str(name.get("value") or "")
    if isinstance(name, str):
        return name
    return ""


def _places_same(
    left_handle: str | None,
    left_title: str | None,
    right_handle: str | None,
    right_title: str | None,
    *,
    left_place: dict[str, Any] | None = None,
    right_place: dict[str, Any] | None = None,
) -> bool | None:
    """Compare places, returning ``None`` for an ambiguous identity.

    Equal handles are authoritative. Otherwise coordinates and place
    type/name are used when available. A shared title on two distinct
    handles is ambiguous rather than proof of equality; a title that is a
    more specific hierarchical form of the other is treated as the same
    place.
    """

    if left_handle and right_handle and left_handle == right_handle:
        return True
    left_norm = _norm(left_title)
    right_norm = _norm(right_title)
    if not left_norm or not right_norm:
        return None

    left_type = _norm(left_place.get("place_type")) if left_place else ""
    right_type = _norm(right_place.get("place_type")) if right_place else ""
    left_name = _norm(_place_name_value(left_place)) if left_place else ""
    right_name = _norm(_place_name_value(right_place)) if right_place else ""
    metadata_conflict = bool(
        (left_type and right_type and left_type != right_type)
        or (left_name and right_name and left_name != right_name)
    )

    left_lat = _coordinate(left_place.get("lat")) if left_place else None
    left_long = _coordinate(left_place.get("long")) if left_place else None
    right_lat = _coordinate(right_place.get("lat")) if right_place else None
    right_long = _coordinate(right_place.get("long")) if right_place else None
    if metadata_conflict:
        # Metadata disagreement must not be overridden by coordinate or
        # title-prefix equality.
        if (
            left_lat is not None
            and left_long is not None
            and right_lat is not None
            and right_long is not None
            and (abs(left_lat - right_lat) > 1e-6 or abs(left_long - right_long) > 1e-6)
        ):
            return False
        return None
    if (
        left_lat is not None
        and left_long is not None
        and right_lat is not None
        and right_long is not None
    ):
        if abs(left_lat - right_lat) <= 1e-6 and abs(left_long - right_long) <= 1e-6:
            return True
        return False

    if left_norm == right_norm:
        return None

    left_tokens = left_norm.split()
    right_tokens = right_norm.split()
    if (
        left_tokens == right_tokens[: len(left_tokens)]
        or right_tokens == left_tokens[: len(right_tokens)]
    ):
        return True
    return False


async def _fetch_one(
    ctx: Context,
    object_type: str,
    handle: str,
    *,
    budget: Any | None = None,
) -> dict[str, Any]:
    if not _budget_spend(budget):
        raise ToolError(
            f"Privacy lookup budget exhausted before reading {object_type}."
        )
    path = f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}"
    payload = await _budgeted_await(
        budget,
        client(ctx).get_json(path, params={"strip": "true"}),
    )
    if not isinstance(payload, dict):
        raise ToolError(f"Could not read {object_type} {handle}")
    return payload


async def _fetch_many(
    ctx: Context,
    object_type: str,
    handles: Iterable[Any],
    cap: int,
) -> tuple[list[dict[str, Any]], bool, list[str]]:
    """Fetch handles and report truncation/incompleteness and dangling handles.

    The second return value is true when the cap was exceeded or any
    requested handle was not returned. The third lists requested handles
    (within ``cap``) that the API did not return, so callers can
    distinguish a complete fetch from missing/dangling references.
    """

    return await FetchBatcher(ctx).fetch(object_type, handles, cap)


def _nested_handles(value: Any, field_name: str) -> list[str]:
    """Collect string handles stored under ``field_name`` recursively."""

    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key == field_name:
                entries = item if isinstance(item, list) else [item]
                found.extend(
                    entry for entry in entries if isinstance(entry, str) and entry
                )
            else:
                found.extend(_nested_handles(item, field_name))
    elif isinstance(value, list):
        for item in value:
            found.extend(_nested_handles(item, field_name))
    return found


async def prefetch_person_evidence(
    batcher: FetchBatcher,
    handles: Iterable[Any],
    *,
    include_family: bool,
    include_notes: bool,
    include_media: bool,
    max_citations: int,
    family_handles: Iterable[Any] = (),
) -> None:
    """Prefetch the union of person-bundle references in batched calls.

    Family group sheets call this once for all members so per-member bundle
    construction is served from the shared batcher cache instead of issuing
    one list request per member and reference type.
    """

    people, _truncated, _missing = await batcher.fetch(
        "person", handles, max(len(_dedupe(handles)), 1)
    )
    families: list[dict[str, Any]] = []
    requested_families = _dedupe(
        handle for handle in family_handles if isinstance(handle, str) and handle
    )
    if include_family:
        requested_families = _dedupe(
            [
                *requested_families,
                *(
                    handle
                    for person in people
                    for handle in [
                        *(person.get("family_list") or []),
                        *(person.get("parent_family_list") or []),
                    ]
                    if isinstance(handle, str) and handle
                ),
            ]
        )
    if requested_families:
        families, _family_truncated, _family_missing = await batcher.fetch(
            "family",
            requested_families,
            max(len(requested_families), 1),
        )

    event_handles = _dedupe(
        [
            *(
                ref
                for person in people
                for ref in _ref_handles(person.get("event_ref_list"))
            ),
            *(
                ref
                for family in families
                for ref in _ref_handles(family.get("event_ref_list"))
            ),
        ]
    )
    events, _events_truncated, _events_missing = await batcher.fetch(
        "event", event_handles, max(len(event_handles), 1)
    )

    place_handles = _dedupe(
        [
            *(event.get("place") for event in events if event.get("place")),
            *(
                lds.get("place")
                for person in people
                for lds in person.get("lds_ord_list") or []
                if isinstance(lds, dict) and lds.get("place")
            ),
        ]
    )
    places, _places_truncated, _places_missing = await batcher.fetch(
        "place", place_handles, max(len(place_handles), 1)
    )

    citation_handles = _dedupe(
        handle
        for record in [*people, *families, *events, *places]
        for handle in _nested_handles(record, "citation_list")
    )
    citations, _citations_truncated, _citations_missing = await batcher.fetch(
        "citation",
        citation_handles,
        max(min(len(citation_handles), max_citations), 1),
    )
    source_handles = _dedupe(
        citation.get("source_handle")
        for citation in citations
        if isinstance(citation.get("source_handle"), str)
        and citation.get("source_handle")
    )
    sources, _sources_truncated, _sources_missing = await batcher.fetch(
        "source", source_handles, max(len(source_handles), 1)
    )

    if include_notes:
        note_handles = _dedupe(
            handle
            for record in [
                *people,
                *families,
                *events,
                *places,
                *citations,
                *sources,
            ]
            for handle in _nested_handles(record, "note_list")
        )
        await batcher.fetch("note", note_handles, max(len(note_handles), 1))
    if include_media:
        media_handles = _dedupe(
            handle
            for record in [
                *people,
                *families,
                *events,
                *places,
                *citations,
                *sources,
            ]
            for handle in _ref_handles(record.get("media_list"))
        )
        await batcher.fetch("media", media_handles, max(len(media_handles), 1))


def _source_summary(source: dict[str, Any]) -> dict[str, Any]:
    return {
        "handle": source.get("handle"),
        "gramps_id": source.get("gramps_id"),
        "title": source.get("title"),
        "author": source.get("author"),
        "pubinfo": source.get("pubinfo"),
        "repository_handles": [
            ref.get("ref")
            for ref in source.get("reporef_list") or []
            if isinstance(ref, dict) and ref.get("ref")
        ],
    }


def _citation_evidence(
    citation: dict[str, Any],
    source_map: dict[str, dict[str, Any]],
    attached_to: list[str],
    *,
    attached_direct: list[str] | None = None,
    attached_inherited: list[str] | None = None,
    truncated_source_handles: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    source_handle = citation.get("source_handle")
    source = source_map.get(source_handle) if source_handle else None
    if not source_handle:
        source_status = "missing"
    elif source is not None:
        source_status = "fetched"
    elif source_handle in truncated_source_handles:
        source_status = "truncated"
    else:
        source_status = "missing"
    source_payload = _source_summary(source) if source is not None else None
    return {
        "citation_handle": citation.get("handle"),
        "citation_gramps_id": citation.get("gramps_id"),
        "page": citation.get("page"),
        "confidence": citation.get("confidence"),
        "confidence_label": _confidence_label(citation.get("confidence")),
        "citation_date": citation.get("date"),
        "source_handle": source_handle,
        "source": source_payload,
        "source_status": source_status,
        "note_count": len(citation.get("note_list") or []),
        "media_count": len(citation.get("media_list") or []),
        "attached_to": sorted(set(attached_to)),
        "attached_to_direct": sorted(set(attached_direct or [])),
        "attached_to_inherited": sorted(set(attached_inherited or [])),
    }


def _add_spec(
    specs: list[dict[str, Any]],
    index: dict[str, int],
    *,
    fact_key: str,
    fact_type: str,
    label: str,
    value: Any,
    related: str | None,
    requires_citation: bool,
    citation_handles: Iterable[Any],
    inherited_citation_handles: Iterable[Any] = (),
) -> None:
    direct = _dedupe(
        handle for handle in citation_handles if isinstance(handle, str) and handle
    )
    inherited = _dedupe(
        handle
        for handle in inherited_citation_handles
        if isinstance(handle, str) and handle and handle not in direct
    )
    if fact_key in index:
        existing = specs[index[fact_key]]
        existing["_direct_citation_handles"] = _dedupe(
            [*existing["_direct_citation_handles"], *direct]
        )
        existing["_inherited_citation_handles"] = _dedupe(
            [
                *existing["_inherited_citation_handles"],
                *(
                    handle
                    for handle in inherited
                    if handle not in existing["_direct_citation_handles"]
                ),
            ]
        )
        return
    index[fact_key] = len(specs)
    specs.append(
        {
            "fact_key": fact_key,
            "fact_type": fact_type,
            "label": label,
            "value": value,
            "related": related,
            "requires_citation": requires_citation,
            "_direct_citation_handles": direct,
            "_inherited_citation_handles": inherited,
        }
    )


def _citation_copies(
    handles: Iterable[str],
    citation_map: dict[str, dict[str, Any]],
    *,
    inherited: bool,
) -> list[dict[str, Any]]:
    copies: list[dict[str, Any]] = []
    for handle in handles:
        citation = citation_map.get(handle)
        if citation is not None:
            copies.append({**citation, "inherited": inherited})
    return copies


def _finalize_facts(
    specs: list[dict[str, Any]],
    citations: list[dict[str, Any]],
    source_map: dict[str, dict[str, Any]],
    truncated_citation_handles: set[str],
    truncated_source_handles: frozenset[str] = frozenset(),
    *,
    include_inherited: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, Any]]]:
    attached: dict[str, list[str]] = {}
    attached_direct: dict[str, list[str]] = {}
    attached_inherited: dict[str, list[str]] = {}
    for spec in specs:
        for handle in spec["_direct_citation_handles"]:
            attached.setdefault(handle, []).append(spec["fact_key"])
            attached_direct.setdefault(handle, []).append(spec["fact_key"])
        for handle in spec["_inherited_citation_handles"]:
            attached.setdefault(handle, []).append(spec["fact_key"])
            attached_inherited.setdefault(handle, []).append(spec["fact_key"])
    citation_map: dict[str, dict[str, Any]] = {}
    for citation in citations:
        handle = citation.get("handle")
        if isinstance(handle, str) and handle:
            citation_map[handle] = _citation_evidence(
                citation,
                source_map,
                attached.get(handle, []),
                attached_direct=attached_direct.get(handle, []),
                attached_inherited=attached_inherited.get(handle, []),
                truncated_source_handles=truncated_source_handles,
            )
    facts: list[dict[str, Any]] = []
    for spec in specs:
        direct_handles = spec["_direct_citation_handles"]
        inherited_handles = [
            handle
            for handle in spec["_inherited_citation_handles"]
            if handle not in direct_handles
        ]
        direct_citations = _citation_copies(
            direct_handles, citation_map, inherited=False
        )
        inherited_citations = _citation_copies(
            inherited_handles, citation_map, inherited=True
        )
        direct_missing = [
            handle
            for handle in direct_handles
            if handle not in citation_map and handle not in truncated_citation_handles
        ]
        inherited_missing = [
            handle
            for handle in inherited_handles
            if handle not in citation_map and handle not in truncated_citation_handles
        ]
        direct_truncated = any(
            handle in truncated_citation_handles for handle in direct_handles
        )
        inherited_truncated = any(
            handle in truncated_citation_handles for handle in inherited_handles
        )
        if include_inherited:
            status_citations = [*direct_citations, *inherited_citations]
            status_missing = [*direct_missing, *inherited_missing]
            status_truncated = direct_truncated or inherited_truncated
        else:
            status_citations = direct_citations
            status_missing = direct_missing
            status_truncated = direct_truncated
        source_handles = _dedupe(
            citation.get("source_handle")
            for citation in status_citations
            if citation.get("source_handle")
        )
        inherited_source_handles = _dedupe(
            citation.get("source_handle")
            for citation in inherited_citations
            if citation.get("source_handle")
        )
        confidences: list[int] = []
        inherited_confidences: list[int] = []
        for citation in status_citations:
            raw_confidence = citation.get("confidence")
            if isinstance(raw_confidence, int) and not isinstance(raw_confidence, bool):
                confidences.append(raw_confidence)
        for citation in inherited_citations:
            raw_confidence = citation.get("confidence")
            if isinstance(raw_confidence, int) and not isinstance(raw_confidence, bool):
                inherited_confidences.append(raw_confidence)
        confidence = max(confidences) if confidences else None
        inherited_confidence = (
            max(inherited_confidences) if inherited_confidences else None
        )
        requires_citation = bool(spec["requires_citation"])
        if not requires_citation:
            evidence_status = "not_applicable"
        elif status_citations:
            evidence_status = "cited"
        elif status_truncated:
            # A capped citation fetch may contain the supporting citation;
            # absence from the fetched subset is not evidence of absence.
            evidence_status = "unknown"
        else:
            evidence_status = "uncited"
        facts.append(
            {
                "fact_key": spec["fact_key"],
                "fact_type": spec["fact_type"],
                "label": spec["label"],
                "value": spec["value"],
                "related": spec["related"],
                "requires_citation": requires_citation,
                "evidence_status": evidence_status,
                "citation_handles": _dedupe([*direct_handles, *inherited_handles]),
                "direct_citation_handles": direct_handles,
                "inherited_citation_handles": inherited_handles,
                "citation_count": len(status_citations),
                "direct_citation_count": len(direct_citations),
                "inherited_citation_count": len(inherited_citations),
                "citations_truncated": status_truncated,
                "inherited_citations_truncated": inherited_truncated,
                "missing_citation_handles": status_missing,
                "direct_missing_citation_handles": direct_missing,
                "inherited_missing_citation_handles": inherited_missing,
                "citations": [*direct_citations, *inherited_citations],
                "direct_citations": direct_citations,
                "inherited_citations": inherited_citations,
                "source_count": len(source_handles),
                "source_handles": source_handles,
                "inherited_source_handles": inherited_source_handles,
                "confidence": confidence,
                "confidence_label": _confidence_label(confidence),
                "inherited_confidence": inherited_confidence,
            }
        )
    return facts, list(citation_map.values()), citation_map


def _event_value(event: dict[str, Any], place_map: dict[str, dict[str, Any]]) -> str:
    bits: list[str] = []
    date_text = _date_display(event.get("date"))
    if date_text:
        bits.append(date_text)
    place_handle = event.get("place")
    if place_handle:
        label = _place_label(place_map.get(place_handle))
        if label:
            bits.append(label)
    if not bits and event.get("description"):
        bits.append(str(event["description"]))
    return ", ".join(bits)


def _place_status(
    place_handle: Any,
    place_map: dict[str, dict[str, Any]],
    truncated_place_handles: frozenset[str],
) -> str:
    if not place_handle:
        return "none"
    if place_handle in place_map:
        return "fetched"
    if place_handle in truncated_place_handles:
        return "truncated"
    return "missing"


def _annotate_event_place_facts(
    facts: list[dict[str, Any]],
    event_map: dict[str, dict[str, Any]],
    place_map: dict[str, dict[str, Any]],
    truncated_place_handles: frozenset[str],
) -> None:
    for fact in facts:
        fact_key = str(fact.get("fact_key") or "")
        if not fact_key.startswith("event:"):
            continue
        event = event_map.get(fact_key[len("event:") :])
        if event is None:
            continue
        status = _place_status(event.get("place"), place_map, truncated_place_handles)
        fact["place_status"] = status
        fact["place_complete"] = status in {"none", "fetched"}


def _event_info(
    event: dict[str, Any],
    place_map: dict[str, dict[str, Any]],
    citation_handles: Iterable[Any],
    *,
    family_handle: str | None = None,
    direct_citation_handles: Iterable[Any] | None = None,
    inherited_citation_handles: Iterable[Any] = (),
    truncated_place_handles: frozenset[str] = frozenset(),
    missing_place_handles: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    date = event.get("date") if isinstance(event.get("date"), dict) else None
    place_handle = event.get("place")
    place = place_map.get(place_handle) if place_handle else None
    place_status = _place_status(place_handle, place_map, truncated_place_handles)
    direct = _dedupe(
        handle
        for handle in (
            citation_handles
            if direct_citation_handles is None
            else direct_citation_handles
        )
        if isinstance(handle, str) and handle
    )
    inherited = _dedupe(
        handle
        for handle in inherited_citation_handles
        if isinstance(handle, str) and handle and handle not in direct
    )
    return {
        "handle": event.get("handle"),
        "gramps_id": event.get("gramps_id"),
        "type": event.get("type"),
        "type_key": _norm(event.get("type")),
        "date": date,
        "date_value": _date_display(date) if _date_present(date) else None,
        "place_handle": place_handle,
        "place_value": _place_label(place) if place is not None else None,
        "place_status": place_status,
        "place_complete": place_status in {"none", "fetched"},
        "place_details": (
            {
                "handle": place.get("handle"),
                "title": _place_label(place),
                "name": _place_name_value(place),
                "place_type": place.get("place_type"),
                "lat": place.get("lat"),
                "long": place.get("long"),
            }
            if place is not None
            else None
        ),
        "fact_key": f"event:{event.get('handle')}",
        "citation_handles": _dedupe([*direct, *inherited]),
        "direct_citation_handles": direct,
        "inherited_citation_handles": inherited,
        "family_handle": family_handle,
    }


async def _person_bundle(
    ctx: Context,
    handle: str,
    *,
    include_family: bool,
    include_notes: bool,
    include_media: bool,
    max_citations: int,
    include_inherited: bool = False,
    event_types: frozenset[str] | None = None,
    batcher: FetchBatcher | None = None,
    raw_out: dict[str, dict[str, dict[str, Any]]] | None = None,
    budget: Any | None = None,
) -> dict[str, Any]:
    if batcher is None:
        person = await _fetch_one(ctx, "person", handle, budget=budget)
        batcher = FetchBatcher(ctx, budget=budget)
        batcher.records("person")[handle] = person
    else:
        if budget is not None and batcher.budget is None:
            batcher.budget = budget
        person_items, _person_truncated, _person_missing = await batcher.fetch(
            "person", [handle], 1
        )
        if not person_items:
            raise ToolError(f"Could not read person {handle}")
        person = person_items[0]
    truncated = False
    missing: dict[str, list[str]] = {}

    own_event_handles = _dedupe(
        ref.get("ref")
        for ref in person.get("event_ref_list") or []
        if isinstance(ref, dict) and ref.get("ref")
    )
    family_handles = _dedupe(person.get("family_list") or []) if include_family else []
    parent_family_handles = (
        _dedupe(person.get("parent_family_list") or []) if include_family else []
    )

    families, families_truncated, families_missing = await batcher.fetch(
        "family", family_handles, MAX_FAMILIES
    )
    (
        parent_families,
        parent_families_truncated,
        parent_families_missing,
    ) = await batcher.fetch("family", parent_family_handles, MAX_FAMILIES)
    missing["family"] = _dedupe([*families_missing, *parent_families_missing])
    truncated = (
        truncated
        or families_truncated
        or parent_families_truncated
        or bool(families_missing)
        or bool(parent_families_missing)
    )

    family_event_handles: list[str] = []
    for family in families:
        family_event_handles.extend(_ref_handles(family.get("event_ref_list")))
    event_handles = _dedupe([*own_event_handles, *family_event_handles])
    events, events_truncated, events_missing = await batcher.fetch(
        "event", event_handles, MAX_EVENTS
    )
    missing["event"] = events_missing
    truncated = truncated or events_truncated or bool(events_missing)
    all_event_map: dict[str, dict[str, Any]] = {
        str(event["handle"]): event
        for event in events
        if isinstance(event.get("handle"), str)
    }
    if event_types is None:
        event_map = all_event_map
    else:
        event_map = {
            handle: event
            for handle, event in all_event_map.items()
            if _norm(event.get("type")) in event_types
        }
    events = [event_map[handle] for handle in event_handles if handle in event_map]

    place_handles: list[str] = []
    for event in events:
        if event.get("place"):
            place_handles.append(event["place"])
    for lds in person.get("lds_ord_list") or []:
        if isinstance(lds, dict) and lds.get("place"):
            place_handles.append(lds["place"])
    ordered_place_handles = _dedupe(
        handle for handle in place_handles if isinstance(handle, str) and handle
    )
    truncated_place_handles = frozenset(ordered_place_handles[MAX_PLACES:])
    places, places_truncated, places_missing = await batcher.fetch(
        "place", ordered_place_handles, MAX_PLACES
    )
    missing["place"] = places_missing
    missing_place_handles = frozenset(places_missing)
    truncated = truncated or places_truncated or bool(places_missing)
    place_map: dict[str, dict[str, Any]] = {
        str(place["handle"]): place
        for place in places
        if isinstance(place.get("handle"), str)
    }

    specs: list[dict[str, Any]] = []
    index: dict[str, int] = {}
    person_name = _name_display(person.get("primary_name"))
    _add_spec(
        specs,
        index,
        fact_key="person",
        fact_type="Person",
        label="Person",
        value=person_name or person.get("handle") or handle,
        related=None,
        requires_citation=True,
        citation_handles=person.get("citation_list") or [],
    )
    primary_name = person.get("primary_name")
    if isinstance(primary_name, dict):
        _add_spec(
            specs,
            index,
            fact_key="name:primary",
            fact_type="Name",
            label="Primary name",
            value=_name_display(primary_name),
            related=None,
            requires_citation=True,
            citation_handles=primary_name.get("citation_list") or [],
        )
    for position, name in enumerate(person.get("alternate_names") or []):
        if not isinstance(name, dict):
            continue
        _add_spec(
            specs,
            index,
            fact_key=f"name:alternate:{position}",
            fact_type="Name",
            label="Alternate name",
            value=_name_display(name),
            related=None,
            requires_citation=True,
            citation_handles=name.get("citation_list") or [],
        )
    gender = person.get("gender")
    gender_label = (
        GENDER_LABELS.get(gender, "unknown")
        if isinstance(gender, int) and not isinstance(gender, bool)
        else "unknown"
    )
    _add_spec(
        specs,
        index,
        fact_key="gender",
        fact_type="Gender",
        label="Gender",
        value=gender_label,
        related=None,
        requires_citation=False,
        citation_handles=[],
    )
    for position, attribute in enumerate(person.get("attribute_list") or []):
        if not isinstance(attribute, dict):
            continue
        _add_spec(
            specs,
            index,
            fact_key=f"attribute:{position}",
            fact_type="Attribute",
            label=str(attribute.get("type") or "Attribute"),
            value=attribute.get("value"),
            related=None,
            requires_citation=True,
            citation_handles=attribute.get("citation_list") or [],
        )
    for position, address in enumerate(person.get("address_list") or []):
        if not isinstance(address, dict):
            continue
        _add_spec(
            specs,
            index,
            fact_key=f"address:{position}",
            fact_type="Address",
            label="Address",
            value=_address_display(address),
            related=None,
            requires_citation=True,
            citation_handles=address.get("citation_list") or [],
        )

    event_infos: list[dict[str, Any]] = []
    for event_handle in own_event_handles:
        event_obj = event_map.get(event_handle)
        if event_obj is None:
            continue
        info = _event_info(
            event_obj,
            place_map,
            event_obj.get("citation_list") or [],
            truncated_place_handles=truncated_place_handles,
            missing_place_handles=missing_place_handles,
        )
        event_infos.append(info)
        _add_spec(
            specs,
            index,
            fact_key=f"event:{event_handle}",
            fact_type=str(event_obj.get("type") or "Event"),
            label=str(event_obj.get("type") or "Event"),
            value=_event_value(event_obj, place_map),
            related=event_handle,
            requires_citation=True,
            citation_handles=event_obj.get("citation_list") or [],
        )

    family_event_infos: list[dict[str, Any]] = []
    for family in families:
        family_handle = family.get("handle")
        if not isinstance(family_handle, str):
            continue
        family_citations = family.get("citation_list") or []
        _add_spec(
            specs,
            index,
            fact_key=f"family:{family_handle}",
            fact_type="Family",
            label="Family",
            value=family.get("type") or "Family",
            related=family_handle,
            requires_citation=True,
            citation_handles=family_citations,
        )
        for ref in family.get("event_ref_list") or []:
            if not isinstance(ref, dict) or not ref.get("ref"):
                continue
            event_obj = event_map.get(ref["ref"])
            if event_obj is None:
                continue
            event_citations = event_obj.get("citation_list") or []
            info = _event_info(
                event_obj,
                place_map,
                event_citations,
                family_handle=family_handle,
                direct_citation_handles=event_citations,
                inherited_citation_handles=family_citations,
                truncated_place_handles=truncated_place_handles,
                missing_place_handles=missing_place_handles,
            )
            family_event_infos.append(info)
            _add_spec(
                specs,
                index,
                fact_key=f"event:{ref['ref']}",
                fact_type=str(event_obj.get("type") or "Event"),
                label=str(event_obj.get("type") or "Event"),
                value=_event_value(event_obj, place_map),
                related=ref["ref"],
                requires_citation=True,
                citation_handles=event_citations,
                inherited_citation_handles=family_citations,
            )
        for child_ref in family.get("child_ref_list") or []:
            if not isinstance(child_ref, dict) or not child_ref.get("ref"):
                continue
            _add_spec(
                specs,
                index,
                fact_key=f"child:{family_handle}:{child_ref['ref']}",
                fact_type="Child",
                label="Child",
                value=child_ref["ref"],
                related=child_ref["ref"],
                requires_citation=True,
                citation_handles=child_ref.get("citation_list") or [],
                inherited_citation_handles=family_citations,
            )

    for family in parent_families:
        family_handle = family.get("handle")
        if not isinstance(family_handle, str):
            continue
        family_citations = family.get("citation_list") or []
        matching_refs = [
            ref
            for ref in family.get("child_ref_list") or []
            if isinstance(ref, dict) and ref.get("ref") == handle
        ]
        child_citations: list[str] = []
        for ref in matching_refs:
            child_citations.extend(ref.get("citation_list") or [])
        parents = _dedupe([family.get("father_handle"), family.get("mother_handle")])
        _add_spec(
            specs,
            index,
            fact_key=f"parent_family:{family_handle}",
            fact_type="ParentFamily",
            label="Parents",
            value=" / ".join(str(parent) for parent in parents),
            related=family_handle,
            requires_citation=True,
            citation_handles=child_citations,
            inherited_citation_handles=family_citations,
        )

    for position, lds in enumerate(person.get("lds_ord_list") or []):
        if not isinstance(lds, dict):
            continue
        bits = []
        if lds.get("type") is not None:
            bits.append(f"type {lds['type']}")
        if lds.get("status") is not None:
            bits.append(f"status {lds['status']}")
        if lds.get("temple"):
            bits.append(str(lds["temple"]))
        _add_spec(
            specs,
            index,
            fact_key=f"lds:{position}",
            fact_type="LDS",
            label="LDS ordinance",
            value=", ".join(bits),
            related=lds.get("famc"),
            requires_citation=True,
            citation_handles=lds.get("citation_list") or [],
        )
    for position, association in enumerate(person.get("person_ref_list") or []):
        if not isinstance(association, dict):
            continue
        _add_spec(
            specs,
            index,
            fact_key=f"association:{position}",
            fact_type="Association",
            label=str(association.get("rel") or "Association"),
            value=association.get("ref"),
            related=association.get("ref"),
            requires_citation=True,
            citation_handles=association.get("citation_list") or [],
        )
    if include_media:
        for position, media_ref in enumerate(person.get("media_list") or []):
            if not isinstance(media_ref, dict):
                continue
            _add_spec(
                specs,
                index,
                fact_key=f"media:{position}",
                fact_type="Media",
                label="Media",
                value=media_ref.get("ref"),
                related=media_ref.get("ref"),
                requires_citation=True,
                citation_handles=media_ref.get("citation_list") or [],
            )

    citation_handles = _dedupe(
        handle
        for spec in specs
        for handle in [
            *spec["_direct_citation_handles"],
            *spec["_inherited_citation_handles"],
        ]
    )
    citations, citations_truncated, citations_missing = await batcher.fetch(
        "citation", citation_handles, max_citations
    )
    missing["citation"] = citations_missing
    truncated = truncated or citations_truncated or bool(citations_missing)
    truncated_citation_handles = set(citation_handles[max_citations:])
    source_handles = _dedupe(
        citation.get("source_handle")
        for citation in citations
        if isinstance(citation.get("source_handle"), str)
        and citation.get("source_handle")
    )
    truncated_source_handles = frozenset(source_handles[MAX_SOURCES:])
    sources, sources_truncated, sources_missing = await batcher.fetch(
        "source", source_handles, MAX_SOURCES
    )
    missing["source"] = sources_missing
    truncated = truncated or sources_truncated or bool(sources_missing)
    source_map: dict[str, dict[str, Any]] = {
        str(source["handle"]): source
        for source in sources
        if isinstance(source.get("handle"), str)
    }

    note_handles: list[str] = []
    media_handles: list[str] = []
    if include_notes:
        note_handles.extend(person.get("note_list") or [])
        for name in [primary_name, *(person.get("alternate_names") or [])]:
            if isinstance(name, dict):
                note_handles.extend(name.get("note_list") or [])
        for key in ("attribute_list", "address_list", "lds_ord_list"):
            for item in person.get(key) or []:
                if isinstance(item, dict):
                    note_handles.extend(item.get("note_list") or [])
        for item in person.get("person_ref_list") or []:
            if isinstance(item, dict):
                note_handles.extend(item.get("note_list") or [])
        for ref in person.get("event_ref_list") or []:
            if isinstance(ref, dict):
                note_handles.extend(ref.get("note_list") or [])
        for event in events:
            note_handles.extend(event.get("note_list") or [])
        for family in families:
            note_handles.extend(family.get("note_list") or [])
            for ref in family.get("event_ref_list") or []:
                if isinstance(ref, dict):
                    note_handles.extend(ref.get("note_list") or [])
            for ref in family.get("child_ref_list") or []:
                if isinstance(ref, dict):
                    note_handles.extend(ref.get("note_list") or [])
        for family in parent_families:
            note_handles.extend(family.get("note_list") or [])
            for ref in family.get("event_ref_list") or []:
                if isinstance(ref, dict):
                    note_handles.extend(ref.get("note_list") or [])
            for ref in family.get("child_ref_list") or []:
                if isinstance(ref, dict) and ref.get("ref") == handle:
                    note_handles.extend(ref.get("note_list") or [])
        for citation in citations:
            note_handles.extend(citation.get("note_list") or [])
        for source in sources:
            note_handles.extend(source.get("note_list") or [])
        for place in places:
            note_handles.extend(place.get("note_list") or [])
    if include_media:
        media_handles.extend(_ref_handles(person.get("media_list")))
        for event in events:
            media_handles.extend(_ref_handles(event.get("media_list")))
        for family in [*families, *parent_families]:
            media_handles.extend(_ref_handles(family.get("media_list")))
        for citation in citations:
            media_handles.extend(_ref_handles(citation.get("media_list")))
        for source in sources:
            media_handles.extend(_ref_handles(source.get("media_list")))
        for place in places:
            media_handles.extend(_ref_handles(place.get("media_list")))
    notes: list[dict[str, Any]] = []
    media: list[dict[str, Any]] = []
    if include_notes:
        notes, notes_truncated, notes_missing = await batcher.fetch(
            "note", note_handles, MAX_NOTES
        )
        missing["note"] = notes_missing
        truncated = truncated or notes_truncated or bool(notes_missing)
    if include_media:
        media, media_truncated, media_missing = await batcher.fetch(
            "media", media_handles, MAX_MEDIA
        )
        missing["media"] = media_missing
        truncated = truncated or media_truncated or bool(media_missing)

    facts, citation_list, citation_map = _finalize_facts(
        specs,
        citations,
        source_map,
        truncated_citation_handles,
        truncated_source_handles,
        include_inherited=include_inherited,
    )
    event_info_by_key = {
        info["fact_key"]: info for info in [*event_infos, *family_event_infos]
    }
    for fact in facts:
        fact_event_info = event_info_by_key.get(str(fact.get("fact_key")))
        if fact_event_info is not None:
            fact["place_status"] = fact_event_info["place_status"]
            fact["place_complete"] = fact_event_info["place_complete"]
    person_summary = {
        "handle": person.get("handle") or handle,
        "gramps_id": person.get("gramps_id"),
        "name": person_name,
    }
    own_events_complete = all(
        event_handle in all_event_map for event_handle in own_event_handles
    )
    if raw_out is not None:
        batcher.merge_raw(raw_out)
    return {
        "person": person,
        "person_summary": person_summary,
        "facts": facts,
        "citations": citation_list,
        "citation_map": citation_map,
        "sources": [_source_summary(source) for source in sources],
        "notes": notes,
        "media": media,
        "event_infos": event_infos,
        "family_event_infos": family_event_infos,
        "families": families,
        "parent_families": parent_families,
        "place_map": place_map,
        "events_complete": own_events_complete,
        "missing": missing,
        "truncated": truncated,
    }


def _fact_matches(fact: dict[str, Any], key: str) -> bool:
    fact_key = str(fact.get("fact_key") or "")
    if fact_key == key or fact_key.casefold() == key.casefold():
        return True
    lower = key.casefold()
    if str(fact.get("fact_type") or "").casefold() == lower:
        return True
    if lower in {"name", "primary_name", "primary name"} and fact_key == "name:primary":
        return True
    if lower in {"alternate_name", "alternate name"} and fact_key.startswith(
        "name:alternate:"
    ):
        return True
    prefixes = {
        "event": "event:",
        "family": "family:",
        "parent_family": "parent_family:",
        "child": "child:",
        "attribute": "attribute:",
        "address": "address:",
        "media": "media:",
        "lds": "lds:",
        "association": "association:",
    }
    if lower in prefixes and fact_key.startswith(prefixes[lower]):
        return True
    if lower == "family" and fact_key.startswith("parent_family:"):
        return True
    return False


def _filter_facts(
    facts: list[dict[str, Any]], fact_key: str | None
) -> list[dict[str, Any]]:
    if fact_key is None:
        return facts
    return [fact for fact in facts if _fact_matches(fact, fact_key)]


async def _family_bundle(
    ctx: Context,
    handle: str,
    *,
    max_citations: int,
    include_inherited: bool = False,
    batcher: FetchBatcher | None = None,
    raw_out: dict[str, dict[str, dict[str, Any]]] | None = None,
    budget: Any | None = None,
) -> dict[str, Any]:
    if batcher is None:
        family = await _fetch_one(ctx, "family", handle, budget=budget)
        batcher = FetchBatcher(ctx, budget=budget)
        batcher.records("family")[handle] = family
    else:
        if budget is not None and batcher.budget is None:
            batcher.budget = budget
        family_items, _family_truncated, _family_missing = await batcher.fetch(
            "family", [handle], 1
        )
        if not family_items:
            raise ToolError(f"Could not read family {handle}")
        family = family_items[0]
    truncated = False
    missing: dict[str, list[str]] = {}
    family_citations = family.get("citation_list") or []
    event_handles = _dedupe(
        ref.get("ref")
        for ref in family.get("event_ref_list") or []
        if isinstance(ref, dict) and ref.get("ref")
    )
    events, events_truncated, events_missing = await batcher.fetch(
        "event", event_handles, MAX_EVENTS
    )
    missing["event"] = events_missing
    truncated = truncated or events_truncated or bool(events_missing)
    place_handles = [event.get("place") for event in events if event.get("place")]
    ordered_place_handles = _dedupe(
        handle for handle in place_handles if isinstance(handle, str) and handle
    )
    truncated_place_handles = frozenset(ordered_place_handles[MAX_PLACES:])
    places, places_truncated, places_missing = await batcher.fetch(
        "place", ordered_place_handles, MAX_PLACES
    )
    missing["place"] = places_missing
    truncated = truncated or places_truncated or bool(places_missing)
    place_map: dict[str, dict[str, Any]] = {
        str(place["handle"]): place
        for place in places
        if isinstance(place.get("handle"), str)
    }
    event_map: dict[str, dict[str, Any]] = {
        str(event["handle"]): event
        for event in events
        if isinstance(event.get("handle"), str)
    }

    specs: list[dict[str, Any]] = []
    index: dict[str, int] = {}
    _add_spec(
        specs,
        index,
        fact_key=f"family:{handle}",
        fact_type="Family",
        label="Family",
        value=family.get("type") or "Family",
        related=handle,
        requires_citation=True,
        citation_handles=family_citations,
    )
    for ref in family.get("event_ref_list") or []:
        if not isinstance(ref, dict) or not ref.get("ref"):
            continue
        event = event_map.get(ref["ref"])
        if event is None:
            continue
        _add_spec(
            specs,
            index,
            fact_key=f"event:{ref['ref']}",
            fact_type=str(event.get("type") or "Event"),
            label=str(event.get("type") or "Event"),
            value=_event_value(event, place_map),
            related=ref["ref"],
            requires_citation=True,
            citation_handles=event.get("citation_list") or [],
            inherited_citation_handles=family_citations,
        )
    for child_ref in family.get("child_ref_list") or []:
        if not isinstance(child_ref, dict) or not child_ref.get("ref"):
            continue
        _add_spec(
            specs,
            index,
            fact_key=f"child:{handle}:{child_ref['ref']}",
            fact_type="Child",
            label="Child",
            value=child_ref["ref"],
            related=child_ref["ref"],
            requires_citation=True,
            citation_handles=child_ref.get("citation_list") or [],
            inherited_citation_handles=family_citations,
        )
    for position, attribute in enumerate(family.get("attribute_list") or []):
        if not isinstance(attribute, dict):
            continue
        _add_spec(
            specs,
            index,
            fact_key=f"attribute:{position}",
            fact_type="Attribute",
            label=str(attribute.get("type") or "Attribute"),
            value=attribute.get("value"),
            related=None,
            requires_citation=True,
            citation_handles=attribute.get("citation_list") or [],
        )
    for position, lds in enumerate(family.get("lds_ord_list") or []):
        if not isinstance(lds, dict):
            continue
        _add_spec(
            specs,
            index,
            fact_key=f"lds:{position}",
            fact_type="LDS",
            label="LDS ordinance",
            value=f"type {lds.get('type')}, status {lds.get('status')}",
            related=lds.get("famc"),
            requires_citation=True,
            citation_handles=lds.get("citation_list") or [],
        )
    for position, media_ref in enumerate(family.get("media_list") or []):
        if not isinstance(media_ref, dict):
            continue
        _add_spec(
            specs,
            index,
            fact_key=f"media:{position}",
            fact_type="Media",
            label="Media",
            value=media_ref.get("ref"),
            related=media_ref.get("ref"),
            requires_citation=True,
            citation_handles=media_ref.get("citation_list") or [],
        )
    citation_handles = _dedupe(
        handle
        for spec in specs
        for handle in [
            *spec["_direct_citation_handles"],
            *spec["_inherited_citation_handles"],
        ]
    )
    citations, citations_truncated, citations_missing = await batcher.fetch(
        "citation", citation_handles, max_citations
    )
    missing["citation"] = citations_missing
    truncated = truncated or citations_truncated or bool(citations_missing)
    truncated_citation_handles = set(citation_handles[max_citations:])
    source_handles = _dedupe(
        citation.get("source_handle")
        for citation in citations
        if isinstance(citation.get("source_handle"), str)
        and citation.get("source_handle")
    )
    truncated_source_handles = frozenset(source_handles[MAX_SOURCES:])
    sources, sources_truncated, sources_missing = await batcher.fetch(
        "source", source_handles, MAX_SOURCES
    )
    missing["source"] = sources_missing
    truncated = truncated or sources_truncated or bool(sources_missing)
    source_map: dict[str, dict[str, Any]] = {
        str(source["handle"]): source
        for source in sources
        if isinstance(source.get("handle"), str)
    }
    facts, citation_list, citation_map = _finalize_facts(
        specs,
        citations,
        source_map,
        truncated_citation_handles,
        truncated_source_handles,
        include_inherited=include_inherited,
    )
    _annotate_event_place_facts(facts, event_map, place_map, truncated_place_handles)
    event_infos = [
        _event_info(
            event_map[event_handle],
            place_map,
            event_map[event_handle].get("citation_list") or [],
            family_handle=handle,
            direct_citation_handles=event_map[event_handle].get("citation_list") or [],
            inherited_citation_handles=family_citations,
            truncated_place_handles=truncated_place_handles,
            missing_place_handles=frozenset(places_missing),
        )
        for event_handle in event_handles
        if event_handle in event_map
    ]
    if raw_out is not None:
        batcher.merge_raw(raw_out)
    return {
        "object": family,
        "object_summary": {
            "handle": family.get("handle") or handle,
            "gramps_id": family.get("gramps_id"),
        },
        "facts": facts,
        "citations": citation_list,
        "citation_map": citation_map,
        "sources": [_source_summary(source) for source in sources],
        "event_infos": event_infos,
        "place_map": place_map,
        "events_complete": all(
            event_handle in event_map for event_handle in event_handles
        ),
        "missing": missing,
        "truncated": truncated,
    }


async def _event_bundle(
    ctx: Context,
    handle: str,
    *,
    max_citations: int,
    include_inherited: bool = False,
    batcher: FetchBatcher | None = None,
    raw_out: dict[str, dict[str, dict[str, Any]]] | None = None,
    budget: Any | None = None,
) -> dict[str, Any]:
    if batcher is None:
        event = await _fetch_one(ctx, "event", handle, budget=budget)
        batcher = FetchBatcher(ctx, budget=budget)
        batcher.records("event")[handle] = event
    else:
        if budget is not None and batcher.budget is None:
            batcher.budget = budget
        event_items, _event_truncated, _event_missing = await batcher.fetch(
            "event", [handle], 1
        )
        if not event_items:
            raise ToolError(f"Could not read event {handle}")
        event = event_items[0]
    truncated = False
    missing: dict[str, list[str]] = {}
    place_map: dict[str, dict[str, Any]] = {}
    ordered_place_handles = _dedupe([event["place"]] if event.get("place") else [])
    truncated_place_handles = frozenset(ordered_place_handles[MAX_PLACES:])
    if event.get("place"):
        places, places_truncated, places_missing = await batcher.fetch(
            "place", ordered_place_handles, MAX_PLACES
        )
        missing["place"] = places_missing
        truncated = truncated or places_truncated or bool(places_missing)
        place_map = {
            str(place["handle"]): place
            for place in places
            if isinstance(place.get("handle"), str)
        }
    specs: list[dict[str, Any]] = []
    index: dict[str, int] = {}
    _add_spec(
        specs,
        index,
        fact_key=f"event:{handle}",
        fact_type=str(event.get("type") or "Event"),
        label=str(event.get("type") or "Event"),
        value=_event_value(event, place_map),
        related=handle,
        requires_citation=True,
        citation_handles=event.get("citation_list") or [],
    )
    for position, attribute in enumerate(event.get("attribute_list") or []):
        if not isinstance(attribute, dict):
            continue
        _add_spec(
            specs,
            index,
            fact_key=f"attribute:{position}",
            fact_type="Attribute",
            label=str(attribute.get("type") or "Attribute"),
            value=attribute.get("value"),
            related=None,
            requires_citation=True,
            citation_handles=attribute.get("citation_list") or [],
        )
    for position, media_ref in enumerate(event.get("media_list") or []):
        if not isinstance(media_ref, dict):
            continue
        _add_spec(
            specs,
            index,
            fact_key=f"media:{position}",
            fact_type="Media",
            label="Media",
            value=media_ref.get("ref"),
            related=media_ref.get("ref"),
            requires_citation=True,
            citation_handles=media_ref.get("citation_list") or [],
        )
    citation_handles = _dedupe(
        handle
        for spec in specs
        for handle in [
            *spec["_direct_citation_handles"],
            *spec["_inherited_citation_handles"],
        ]
    )
    citations, citations_truncated, citations_missing = await batcher.fetch(
        "citation", citation_handles, max_citations
    )
    missing["citation"] = citations_missing
    truncated = truncated or citations_truncated or bool(citations_missing)
    truncated_citation_handles = set(citation_handles[max_citations:])
    source_handles = _dedupe(
        citation.get("source_handle")
        for citation in citations
        if isinstance(citation.get("source_handle"), str)
        and citation.get("source_handle")
    )
    truncated_source_handles = frozenset(source_handles[MAX_SOURCES:])
    sources, sources_truncated, sources_missing = await batcher.fetch(
        "source", source_handles, MAX_SOURCES
    )
    missing["source"] = sources_missing
    truncated = truncated or sources_truncated or bool(sources_missing)
    source_map: dict[str, dict[str, Any]] = {
        str(source["handle"]): source
        for source in sources
        if isinstance(source.get("handle"), str)
    }
    facts, citation_list, citation_map = _finalize_facts(
        specs,
        citations,
        source_map,
        truncated_citation_handles,
        truncated_source_handles,
        include_inherited=include_inherited,
    )
    _annotate_event_place_facts(
        facts,
        {str(event.get("handle")): event},
        place_map,
        truncated_place_handles,
    )
    if raw_out is not None:
        batcher.merge_raw(raw_out)
    return {
        "object": event,
        "object_summary": {
            "handle": event.get("handle") or handle,
            "gramps_id": event.get("gramps_id"),
        },
        "facts": facts,
        "citations": citation_list,
        "citation_map": citation_map,
        "sources": [_source_summary(source) for source in sources],
        "missing": missing,
        "truncated": truncated,
    }


async def _place_bundle(
    ctx: Context,
    handle: str,
    *,
    max_citations: int,
    include_inherited: bool = False,
    batcher: FetchBatcher | None = None,
    raw_out: dict[str, dict[str, dict[str, Any]]] | None = None,
    budget: Any | None = None,
) -> dict[str, Any]:
    if batcher is None:
        place = await _fetch_one(ctx, "place", handle, budget=budget)
        batcher = FetchBatcher(ctx, budget=budget)
        batcher.records("place")[handle] = place
    else:
        if budget is not None and batcher.budget is None:
            batcher.budget = budget
        place_items, _place_truncated, _place_missing = await batcher.fetch(
            "place", [handle], 1
        )
        if not place_items:
            raise ToolError(f"Could not read place {handle}")
        place = place_items[0]
    specs: list[dict[str, Any]] = []
    index: dict[str, int] = {}
    _add_spec(
        specs,
        index,
        fact_key="place",
        fact_type="Place",
        label="Place",
        value=_place_label(place),
        related=handle,
        requires_citation=True,
        citation_handles=place.get("citation_list") or [],
    )
    for position, media_ref in enumerate(place.get("media_list") or []):
        if not isinstance(media_ref, dict):
            continue
        _add_spec(
            specs,
            index,
            fact_key=f"media:{position}",
            fact_type="Media",
            label="Media",
            value=media_ref.get("ref"),
            related=media_ref.get("ref"),
            requires_citation=True,
            citation_handles=media_ref.get("citation_list") or [],
        )
    citation_handles = _dedupe(
        handle
        for spec in specs
        for handle in [
            *spec["_direct_citation_handles"],
            *spec["_inherited_citation_handles"],
        ]
    )
    missing: dict[str, list[str]] = {}
    citations, citations_truncated, citations_missing = await batcher.fetch(
        "citation", citation_handles, max_citations
    )
    missing["citation"] = citations_missing
    truncated_citation_handles = set(citation_handles[max_citations:])
    source_handles = _dedupe(
        citation.get("source_handle")
        for citation in citations
        if isinstance(citation.get("source_handle"), str)
        and citation.get("source_handle")
    )
    truncated_source_handles = frozenset(source_handles[MAX_SOURCES:])
    sources, sources_truncated, sources_missing = await batcher.fetch(
        "source", source_handles, MAX_SOURCES
    )
    missing["source"] = sources_missing
    source_map: dict[str, dict[str, Any]] = {
        str(source["handle"]): source
        for source in sources
        if isinstance(source.get("handle"), str)
    }
    facts, citation_list, citation_map = _finalize_facts(
        specs,
        citations,
        source_map,
        truncated_citation_handles,
        truncated_source_handles,
        include_inherited=include_inherited,
    )
    return {
        "object": place,
        "object_summary": {
            "handle": place.get("handle") or handle,
            "gramps_id": place.get("gramps_id"),
        },
        "facts": facts,
        "citations": citation_list,
        "citation_map": citation_map,
        "sources": [_source_summary(source) for source in sources],
        "missing": missing,
        "truncated": (
            citations_truncated
            or sources_truncated
            or bool(citations_missing)
            or bool(sources_missing)
        ),
    }


def _privacy_cached(func):
    """Run a public evidence operation inside one shared privacy cache."""

    @wraps(func)
    async def wrapper(*args, **kwargs):
        with privacy_cache_scope():
            return await func(*args, **kwargs)

    return wrapper


@_privacy_cached
async def gramps_get_person_evidence(
    ctx: Context,
    handle: Handle,
    include_family: bool = True,
    include_notes: bool = True,
    include_media: bool = False,
    max_citations: Annotated[int, Field(ge=1, le=500)] = 100,
    include_inherited: bool = False,
) -> dict[str, Any]:
    """Collect a person's facts with their supporting citations and sources.

    Each fact is keyed (for example ``event:<handle>`` or ``name:primary``)
    and reports whether it is cited, which citations support it, and which
    sources those citations reference. Family events and child/parent-family
    facts keep direct citations separate from inherited family citations;
    by default only direct citations determine evidence status/confidence.
    Set ``include_inherited=True`` to count family-level citations as
    supporting evidence.
    """

    bundle = await _person_bundle(
        ctx,
        handle,
        include_family=include_family,
        include_notes=include_notes,
        include_media=include_media,
        max_citations=max_citations,
        include_inherited=include_inherited,
    )
    return {
        "person": bundle["person_summary"],
        "facts": bundle["facts"],
        "citations": bundle["citations"],
        "sources": bundle["sources"],
        "notes": bundle["notes"],
        "media": bundle["media"],
        "totals": {
            "facts": len(bundle["facts"]),
            "citations": len(bundle["citations"]),
            "sources": len(bundle["sources"]),
            "notes": len(bundle["notes"]),
            "media": len(bundle["media"]),
        },
        "missing_handles": bundle.get("missing", {}),
        "truncated": bundle["truncated"],
    }


def _filter_fact_evidence(
    facts: list[dict[str, Any]],
    citation_map: dict[str, dict[str, Any]],
    sources: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Restrict citations/sources and ``attached_to`` to the returned facts."""

    attached: dict[str, set[str]] = {}
    attached_direct: dict[str, set[str]] = {}
    attached_inherited: dict[str, set[str]] = {}
    for fact in facts:
        fact_key = str(fact.get("fact_key") or "")
        for citation in fact.get("direct_citations") or []:
            handle = citation.get("citation_handle")
            if isinstance(handle, str) and handle:
                attached.setdefault(handle, set()).add(fact_key)
                attached_direct.setdefault(handle, set()).add(fact_key)
        for citation in fact.get("inherited_citations") or []:
            handle = citation.get("citation_handle")
            if isinstance(handle, str) and handle:
                attached.setdefault(handle, set()).add(fact_key)
                attached_inherited.setdefault(handle, set()).add(fact_key)
    relevant = _dedupe(
        citation.get("citation_handle")
        for fact in facts
        for citation in fact.get("citations") or []
        if isinstance(citation.get("citation_handle"), str)
        and citation.get("citation_handle")
    )
    filtered_citations: list[dict[str, Any]] = []
    for handle in relevant:
        citation = citation_map.get(handle)
        if citation is None:
            continue
        filtered_citations.append(
            {
                **citation,
                "attached_to": sorted(attached.get(handle, set())),
                "attached_to_direct": sorted(attached_direct.get(handle, set())),
                "attached_to_inherited": sorted(attached_inherited.get(handle, set())),
            }
        )
    filtered_facts: list[dict[str, Any]] = []
    for fact in facts:
        updated = dict(fact)
        for key in ("citations", "direct_citations", "inherited_citations"):
            copies = []
            for citation in fact.get(key) or []:
                handle = citation.get("citation_handle")
                copies.append(
                    {
                        **citation,
                        "attached_to": sorted(attached.get(str(handle), set())),
                        "attached_to_direct": sorted(
                            attached_direct.get(str(handle), set())
                        ),
                        "attached_to_inherited": sorted(
                            attached_inherited.get(str(handle), set())
                        ),
                    }
                )
            updated[key] = copies
        filtered_facts.append(updated)
    source_handles = {
        citation.get("source_handle")
        for citation in filtered_citations
        if citation.get("source_handle")
    }
    filtered_sources = [
        source for source in sources if source.get("handle") in source_handles
    ]
    return filtered_facts, filtered_citations, filtered_sources


@_privacy_cached
async def gramps_get_fact_evidence(
    ctx: Context,
    object_type: EvidenceObjectType,
    handle: Handle,
    fact_key: Annotated[str | None, Field(min_length=1, max_length=200)] = None,
    max_citations: Annotated[int, Field(ge=1, le=500)] = 100,
    include_inherited: bool = False,
) -> dict[str, Any]:
    """Return evidence for one object, optionally filtered to a single fact.

    ``fact_key`` accepts an exact key such as ``event:abc123`` or an alias
    such as ``birth``, ``name``, or ``marriage``. Top-level citations and
    sources are restricted to those referenced by the returned facts.
    """

    if object_type == "person":
        bundle = await _person_bundle(
            ctx,
            handle,
            include_family=True,
            include_notes=False,
            include_media=True,
            max_citations=max_citations,
            include_inherited=include_inherited,
        )
        summary = bundle["person_summary"]
    elif object_type == "family":
        bundle = await _family_bundle(
            ctx,
            handle,
            max_citations=max_citations,
            include_inherited=include_inherited,
        )
        summary = bundle["object_summary"]
    elif object_type == "event":
        bundle = await _event_bundle(
            ctx,
            handle,
            max_citations=max_citations,
            include_inherited=include_inherited,
        )
        summary = bundle["object_summary"]
    else:
        bundle = await _place_bundle(
            ctx,
            handle,
            max_citations=max_citations,
            include_inherited=include_inherited,
        )
        summary = bundle["object_summary"]
    facts = _filter_facts(bundle["facts"], fact_key)
    facts, citations, sources = _filter_fact_evidence(
        facts, bundle["citation_map"], bundle["sources"]
    )
    return {
        "object_type": object_type,
        "handle": handle,
        "object": summary,
        "fact_key": fact_key,
        "count": len(facts),
        "facts": facts,
        "citations": citations,
        "sources": sources,
        "missing_handles": bundle.get("missing", {}),
        "truncated": bundle["truncated"],
    }


def _conflict_assertions(
    infos: list[dict[str, Any]],
    citation_map: dict[str, dict[str, Any]],
    value_key: str,
    *,
    include_inherited: bool = False,
) -> list[dict[str, Any]]:
    assertions = []
    for info in infos:
        direct_citations = _citation_copies(
            info.get("direct_citation_handles") or [],
            citation_map,
            inherited=False,
        )
        inherited_citations = _citation_copies(
            info.get("inherited_citation_handles") or [],
            citation_map,
            inherited=True,
        )
        status_citations = (
            [*direct_citations, *inherited_citations]
            if include_inherited
            else direct_citations
        )
        source_handles = _dedupe(
            citation.get("source_handle")
            for citation in status_citations
            if citation.get("source_handle")
        )
        assertions.append(
            {
                "event_handle": info["handle"],
                "event_gramps_id": info["gramps_id"],
                "fact_key": info["fact_key"],
                "value": info[value_key],
                "citation_count": len(status_citations),
                "direct_citation_count": len(direct_citations),
                "inherited_citation_count": len(inherited_citations),
                "citations": [*direct_citations, *inherited_citations],
                "direct_citations": direct_citations,
                "inherited_citations": inherited_citations,
                "source_handles": source_handles,
            }
        )
    return assertions


def _ordered_infos(
    pairs: list[tuple[dict[str, Any], dict[str, Any]]],
) -> list[dict[str, Any]]:
    seen: set[str] = set()
    ordered: list[dict[str, Any]] = []
    for left, right in pairs:
        for info in (left, right):
            key = str(info.get("fact_key") or "")
            if key in seen:
                continue
            seen.add(key)
            ordered.append(info)
    return ordered


def _pair_payload(
    pairs: list[tuple[dict[str, Any], dict[str, Any]]], value_key: str
) -> list[dict[str, Any]]:
    return [
        {
            "fact_keys": [left["fact_key"], right["fact_key"]],
            "values": [left[value_key], right[value_key]],
        }
        for left, right in pairs
    ]


def _conflicts_for_group(
    infos: list[dict[str, Any]],
    allowed_types: set[str],
    *,
    scope: str,
    family_handle: str | None,
    citation_map: dict[str, dict[str, Any]],
    tolerance_days: int,
    include_inherited: bool = False,
) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for info in infos:
        if info["type_key"] in allowed_types:
            groups.setdefault(info["type_key"], []).append(info)
    conflicts: list[dict[str, Any]] = []
    for type_key, group in groups.items():
        if len(group) < 2:
            continue
        event_type = str(group[0].get("type") or type_key.title())
        conflict_key = (
            f"{scope}:{family_handle}:{type_key}"
            if family_handle
            else f"{scope}:{type_key}"
        )
        with_dates = [info for info in group if info.get("date_value")]
        date_pairs = [
            (left, right)
            for index, left in enumerate(with_dates)
            for right in with_dates[index + 1 :]
            if _dates_compatible(left.get("date"), right.get("date"), tolerance_days)
            is False
        ]
        if date_pairs:
            involved = _ordered_infos(date_pairs)
            values = _dedupe(info["date_value"] for info in involved)
            conflicts.append(
                {
                    "conflict_key": f"{conflict_key}:date",
                    "scope": scope,
                    **({"family_handle": family_handle} if family_handle else {}),
                    "event_type": event_type,
                    "dimension": "date",
                    "reason": (f"Conflicting {event_type} dates: {', '.join(values)}"),
                    "severity": "conflict",
                    "certainty": "different",
                    "fact_keys": [info["fact_key"] for info in involved],
                    "distinct_values": values,
                    "conflicting_pairs": _pair_payload(date_pairs, "date_value"),
                    "assertions": _conflict_assertions(
                        involved,
                        citation_map,
                        "date_value",
                        include_inherited=include_inherited,
                    ),
                }
            )
        place_data_complete = all(info.get("place_complete", True) for info in group)
        with_places = (
            [info for info in group if info.get("place_value")]
            if place_data_complete
            else []
        )
        place_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        ambiguous_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for index, left in enumerate(with_places):
            for right in with_places[index + 1 :]:
                same = _places_same(
                    left.get("place_handle"),
                    left.get("place_value"),
                    right.get("place_handle"),
                    right.get("place_value"),
                    left_place=left.get("place_details"),
                    right_place=right.get("place_details"),
                )
                if same is False:
                    place_pairs.append((left, right))
                elif same is None:
                    ambiguous_pairs.append((left, right))
        if place_pairs or ambiguous_pairs:
            reported_pairs = place_pairs or ambiguous_pairs
            involved = _ordered_infos(reported_pairs)
            values = _dedupe(info["place_value"] for info in involved)
            certain = bool(place_pairs)
            conflicts.append(
                {
                    "conflict_key": f"{conflict_key}:place",
                    "scope": scope,
                    **({"family_handle": family_handle} if family_handle else {}),
                    "event_type": event_type,
                    "dimension": "place",
                    "reason": (
                        f"Conflicting {event_type} places: {', '.join(values)}"
                        if certain
                        else f"Unverified {event_type} places: {', '.join(values)}"
                    ),
                    "severity": "conflict" if certain else "possible",
                    "certainty": "different" if certain else "unknown",
                    "fact_keys": [info["fact_key"] for info in involved],
                    "distinct_values": values,
                    "conflicting_pairs": _pair_payload(place_pairs, "place_value"),
                    "ambiguous_pairs": _pair_payload(ambiguous_pairs, "place_value"),
                    "assertions": _conflict_assertions(
                        involved,
                        citation_map,
                        "place_value",
                        include_inherited=include_inherited,
                    ),
                }
            )
    return conflicts


@_privacy_cached
async def gramps_find_evidence_conflicts(
    ctx: Context,
    handle: Handle,
    include_family: bool = True,
    date_tolerance_days: Annotated[int, Field(ge=0, le=3660)] = 0,
    max_citations: Annotated[int, Field(ge=1, le=500)] = 100,
    include_inherited: bool = False,
) -> dict[str, Any]:
    """Find incompatible dates or places for repeated vital event types.

    Only event types that should normally be unique are compared: birth,
    death, baptism, christening, burial, and cremation for a person, plus
    marriage, divorce, and annulment for each family. Missing values are
    research gaps, not conflicts. Only assertions involved in an
    incompatible pair are reported; compatible middle assertions are
    omitted.
    """

    bundle = await _person_bundle(
        ctx,
        handle,
        include_family=include_family,
        include_notes=False,
        include_media=False,
        max_citations=max_citations,
        include_inherited=include_inherited,
    )
    conflicts = _conflicts_for_group(
        bundle["event_infos"],
        PERSON_CONFLICT_TYPES,
        scope="person",
        family_handle=None,
        citation_map=bundle["citation_map"],
        tolerance_days=date_tolerance_days,
        include_inherited=include_inherited,
    )
    if include_family:
        for family in bundle["families"]:
            family_handle = family.get("handle")
            if not isinstance(family_handle, str):
                continue
            infos = [
                info
                for info in bundle["family_event_infos"]
                if info.get("family_handle") == family_handle
            ]
            conflicts.extend(
                _conflicts_for_group(
                    infos,
                    FAMILY_CONFLICT_TYPES,
                    scope="family",
                    family_handle=family_handle,
                    citation_map=bundle["citation_map"],
                    tolerance_days=date_tolerance_days,
                    include_inherited=include_inherited,
                )
            )
    return {
        "handle": handle,
        "count": len(conflicts),
        "conflicts": conflicts,
        "missing_handles": bundle.get("missing", {}),
        "place_data_complete": all(
            info.get("place_complete", True)
            for info in [
                *bundle["event_infos"],
                *bundle["family_event_infos"],
            ]
        ),
        "truncated": bundle["truncated"],
    }


async def _related_note_handles(
    ctx: Context,
    object_type: str,
    obj: dict[str, Any],
    *,
    person_handle: str | None = None,
    include_family: bool = True,
) -> tuple[list[tuple[str, str, str, Any]], bool, dict[str, list[str]]]:
    """Collect related note handles with their origin objects.

    Each tuple is ``(note_handle, origin_type, origin_handle,
    origin_gramps_id)``. Parent-family child references are restricted to
    the requested person so siblings' notes are not attributed to them.
    The third return value reports dangling handles by object type.
    """

    handles: list[tuple[str, str, str, Any]] = []
    missing: dict[str, list[str]] = {}
    truncated = False

    def add(
        values: Any, origin_type: str, origin_handle: Any, origin_gramps_id: Any
    ) -> None:
        if not isinstance(origin_handle, str) or not origin_handle:
            return
        for note_handle in values or []:
            if isinstance(note_handle, str) and note_handle:
                handles.append(
                    (
                        note_handle,
                        origin_type,
                        origin_handle,
                        origin_gramps_id,
                    )
                )

    if object_type == "person":
        person_handle = person_handle or obj.get("handle")
        for name in [
            obj.get("primary_name"),
            *(obj.get("alternate_names") or []),
        ]:
            if isinstance(name, dict):
                add(
                    name.get("note_list"),
                    "person",
                    person_handle,
                    obj.get("gramps_id"),
                )
        for key in (
            "attribute_list",
            "address_list",
            "lds_ord_list",
            "person_ref_list",
            "media_list",
        ):
            for item in obj.get(key) or []:
                if isinstance(item, dict):
                    add(
                        item.get("note_list"),
                        "person",
                        person_handle,
                        obj.get("gramps_id"),
                    )
        for ref in obj.get("event_ref_list") or []:
            if isinstance(ref, dict):
                add(
                    ref.get("note_list"),
                    "person",
                    person_handle,
                    obj.get("gramps_id"),
                )
        event_handles = _ref_handles(obj.get("event_ref_list"))
        events, events_truncated, events_missing = await _fetch_many(
            ctx, "event", event_handles, MAX_EVENTS
        )
        missing["event"] = _dedupe([*missing.get("event", []), *events_missing])
        truncated = truncated or events_truncated or bool(events_missing)
        for event in events:
            add(
                event.get("note_list"),
                "event",
                event.get("handle"),
                event.get("gramps_id"),
            )
        if include_family:
            own_family_handles = _dedupe(obj.get("family_list") or [])
            parent_family_handles = _dedupe(obj.get("parent_family_list") or [])
            family_handles = _dedupe([*own_family_handles, *parent_family_handles])
            families, families_truncated, families_missing = await _fetch_many(
                ctx, "family", family_handles, MAX_FAMILIES
            )
            missing["family"] = _dedupe([*missing.get("family", []), *families_missing])
            truncated = truncated or families_truncated or bool(families_missing)
            family_event_handles: list[str] = []
            for family in families:
                family_handle = family.get("handle")
                family_gramps_id = family.get("gramps_id")
                add(
                    family.get("note_list"),
                    "family",
                    family_handle,
                    family_gramps_id,
                )
                is_parent_family = (
                    family_handle in parent_family_handles
                    and family_handle not in own_family_handles
                )
                for ref in family.get("child_ref_list") or []:
                    if not isinstance(ref, dict):
                        continue
                    if is_parent_family and ref.get("ref") != person_handle:
                        continue
                    add(
                        ref.get("note_list"),
                        "family",
                        family_handle,
                        family_gramps_id,
                    )
                for ref in family.get("event_ref_list") or []:
                    if not isinstance(ref, dict):
                        continue
                    add(
                        ref.get("note_list"),
                        "family",
                        family_handle,
                        family_gramps_id,
                    )
                    if ref.get("ref"):
                        family_event_handles.append(ref["ref"])
            (
                family_events,
                family_events_truncated,
                family_events_missing,
            ) = await _fetch_many(ctx, "event", family_event_handles, MAX_EVENTS)
            missing["event"] = _dedupe(
                [*missing.get("event", []), *family_events_missing]
            )
            truncated = (
                truncated or family_events_truncated or bool(family_events_missing)
            )
            for event in family_events:
                add(
                    event.get("note_list"),
                    "event",
                    event.get("handle"),
                    event.get("gramps_id"),
                )
    elif object_type == "family":
        for key in ("attribute_list", "lds_ord_list", "media_list"):
            for item in obj.get(key) or []:
                if isinstance(item, dict):
                    add(
                        item.get("note_list"),
                        "family",
                        obj.get("handle"),
                        obj.get("gramps_id"),
                    )
        for ref in obj.get("child_ref_list") or []:
            if isinstance(ref, dict):
                add(
                    ref.get("note_list"),
                    "family",
                    obj.get("handle"),
                    obj.get("gramps_id"),
                )
        for ref in obj.get("event_ref_list") or []:
            if isinstance(ref, dict):
                add(
                    ref.get("note_list"),
                    "family",
                    obj.get("handle"),
                    obj.get("gramps_id"),
                )
        event_handles = _ref_handles(obj.get("event_ref_list"))
        events, events_truncated, events_missing = await _fetch_many(
            ctx, "event", event_handles, MAX_EVENTS
        )
        missing["event"] = _dedupe([*missing.get("event", []), *events_missing])
        truncated = truncated or events_truncated or bool(events_missing)
        for event in events:
            add(
                event.get("note_list"),
                "event",
                event.get("handle"),
                event.get("gramps_id"),
            )
    elif object_type in {"event", "place", "source", "citation"}:
        for key in ("attribute_list", "media_list"):
            for item in obj.get(key) or []:
                if isinstance(item, dict):
                    add(
                        item.get("note_list"),
                        object_type,
                        obj.get("handle"),
                        obj.get("gramps_id"),
                    )
    return handles, truncated, missing


def _entry_sort_key(entry: dict[str, Any]) -> datetime:
    value = entry.get("created_at")
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(
                value.replace("Z", "+00:00").replace("z", "+00:00")
            )
        except ValueError:
            pass
        else:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
    return datetime.min.replace(tzinfo=timezone.utc)


async def _collect_research_entries(
    ctx: Context,
    object_type: str,
    handle: str,
    *,
    include_related: bool,
    limit: int,
    include_family: bool = True,
) -> dict[str, Any]:
    obj = await _fetch_one(ctx, object_type, handle)
    note_origins: dict[str, list[dict[str, Any]]] = {}

    def add_note(
        note_handle: Any,
        origin_type: str,
        origin_handle: Any,
        origin_gramps_id: Any,
    ) -> None:
        if not isinstance(note_handle, str) or not note_handle:
            return
        origin = {
            "object_type": origin_type,
            "handle": origin_handle,
            "gramps_id": origin_gramps_id,
        }
        origins = note_origins.setdefault(note_handle, [])
        if origin not in origins:
            origins.append(origin)

    for note_handle in obj.get("note_list") or []:
        add_note(note_handle, object_type, handle, obj.get("gramps_id"))
    related_truncated = False
    related_missing: dict[str, list[str]] = {}
    if include_related:
        related, related_truncated, related_missing = await _related_note_handles(
            ctx,
            object_type,
            obj,
            person_handle=handle,
            include_family=include_family,
        )
        for note_handle, origin_type, origin_handle, origin_gramps_id in related:
            add_note(note_handle, origin_type, origin_handle, origin_gramps_id)
    note_handles = list(note_origins)
    notes, notes_truncated, notes_missing = await _fetch_many(
        ctx, "note", note_handles, MAX_NOTES
    )
    missing_handles = {
        key: _dedupe(
            [
                *related_missing.get(key, []),
                *(notes_missing if key == "note" else []),
            ]
        )
        for key in {*related_missing, "note"}
    }
    entries: list[dict[str, Any]] = []
    malformed: list[dict[str, Any]] = []
    for note in notes:
        text = _note_text(note)
        if MARKER not in text:
            continue
        origins = note_origins.get(str(note.get("handle")), [])
        try:
            entry = parse_entry(text)
        except ValueError as exc:
            malformed.append(
                {
                    "note_handle": note.get("handle"),
                    "note_gramps_id": note.get("gramps_id"),
                    "error": str(exc),
                    "origin": origins[0] if origins else None,
                    "origins": origins,
                    "origin_known": True,
                }
            )
            continue
        entry = dict(entry)
        entry["note_handle"] = note.get("handle")
        entry["note_gramps_id"] = note.get("gramps_id")
        entry["origin"] = origins[0] if origins else None
        entry["origins"] = origins
        entry["origin_known"] = True
        entries.append(entry)
    entries.sort(key=_entry_sort_key, reverse=True)
    total = len(entries)
    missing_any = any(missing_handles.values())
    return {
        "entries": entries[:limit],
        "count": total,
        "malformed": malformed,
        "notes_scanned": len(notes),
        "missing_handles": missing_handles,
        "truncated": (
            notes_truncated or related_truncated or missing_any or total > limit
        ),
    }


@_privacy_cached
async def gramps_get_research_log(
    ctx: Context,
    object_type: ResearchLogObjectType,
    handle: Handle,
    include_related: bool = False,
    limit: Annotated[int, Field(ge=1, le=200)] = 50,
    include_family: bool = True,
) -> dict[str, Any]:
    """Read research-log entries stored in notes attached to an object.

    Related notes include event-reference notes and family notes. For a
    person's parent families only the matching child reference is used;
    set ``include_family=False`` to omit family-related notes.
    """

    result = await _collect_research_entries(
        ctx,
        object_type,
        handle,
        include_related=include_related,
        limit=limit,
        include_family=include_family,
    )
    return {
        "object_type": object_type,
        "handle": handle,
        "count": result["count"],
        "entries": result["entries"],
        "malformed": result["malformed"],
        "notes_scanned": result["notes_scanned"],
        "missing_handles": result.get("missing_handles", {}),
        "truncated": result["truncated"],
    }


@_privacy_cached
async def gramps_list_research_logs(
    ctx: Context,
    page: Annotated[int, Field(ge=1, le=10000)] = 1,
    pagesize: Annotated[int, Field(ge=1, le=100)] = 50,
    max_scan: Annotated[int, Field(ge=1, le=5000)] = 500,
    result: Literal["found", "not_found", "inconclusive", "partial"] | None = None,
) -> dict[str, Any]:
    """Scan notes for research-log entries, newest first.

    At most ``max_scan`` notes are read from the start of the notes
    collection. The returned entries are sorted newest first within that
    scanned subset; this is not a tree-wide newest-notes query. ``result``
    filters by the outcome recorded in the entry.
    """

    entries: list[dict[str, Any]] = []
    malformed: list[dict[str, Any]] = []
    scanned = 0
    total_notes: int | None = None
    current_page = 1
    page_size = 100

    async def note_origins(note_handle: Any) -> tuple[list[dict[str, Any]], bool]:
        """Return backlink origins for a note, or mark them uncheckable."""

        if not isinstance(note_handle, str) or not note_handle:
            return [], False
        try:
            payload = await client(ctx).get_json(
                f"/api/notes/{quote(note_handle, safe='')}",
                params={"backlinks": "true", "strip": "true"},
            )
        except Exception:
            return [], False
        backlinks = payload.get("backlinks") if isinstance(payload, dict) else None
        if not isinstance(backlinks, dict):
            return [], False
        origins: list[dict[str, Any]] = []
        for object_type, handles in backlinks.items():
            if not isinstance(handles, list):
                continue
            for handle in handles:
                if isinstance(handle, str) and handle:
                    origins.append(
                        {
                            "object_type": object_type,
                            "handle": handle,
                            "gramps_id": None,
                        }
                    )
        return origins, True

    while scanned < max_scan:
        payload = await client(ctx).get_list(
            "/api/notes/",
            params={
                "page": current_page,
                "pagesize": page_size,
                "strip": "true",
            },
        )
        batch = payload.get("items")
        if not isinstance(batch, list) or not batch:
            break
        if isinstance(payload.get("total"), int):
            total_notes = payload["total"]
        remaining = max_scan - scanned
        for note in batch[:remaining]:
            if not isinstance(note, dict):
                continue
            text = _note_text(note)
            if MARKER not in text:
                continue
            origins, origins_known = await note_origins(note.get("handle"))
            try:
                entry = parse_entry(text)
            except ValueError as exc:
                malformed.append(
                    {
                        "note_handle": note.get("handle"),
                        "note_gramps_id": note.get("gramps_id"),
                        "error": str(exc),
                        "origin": origins[0] if origins else None,
                        "origins": origins,
                        "origin_known": origins_known,
                    }
                )
                continue
            if result is not None and entry.get("result") != result:
                continue
            entry = dict(entry)
            entry["note_handle"] = note.get("handle")
            entry["note_gramps_id"] = note.get("gramps_id")
            entry["origin"] = origins[0] if origins else None
            entry["origins"] = origins
            entry["origin_known"] = origins_known
            entries.append(entry)
        scanned += min(len(batch), remaining)
        if total_notes is not None and scanned >= total_notes:
            break
        if len(batch) < page_size:
            break
        current_page += 1
    entries.sort(key=_entry_sort_key, reverse=True)
    start = (page - 1) * pagesize
    page_entries = entries[start : start + pagesize]
    if total_notes is not None:
        has_more_notes = scanned < total_notes
    else:
        has_more_notes = scanned >= max_scan
    return {
        "page": page,
        "pagesize": pagesize,
        "result": result,
        "count": len(page_entries),
        "total": len(entries),
        "scanned": scanned,
        "entries": page_entries,
        "malformed": malformed,
        "truncated": bool(has_more_notes and scanned >= max_scan),
    }


_SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2, "info": 3}


def _gap(
    gap_type: str,
    severity: str,
    *,
    fact_key: str | None = None,
    message: str | None = None,
    certainty: str | None = None,
) -> dict[str, Any]:
    gap = {
        "type": gap_type,
        "gap": gap_type,
        "severity": severity,
        "fact_key": fact_key,
        "message": message or gap_type.replace("_", " "),
    }
    if certainty is not None:
        gap["certainty"] = certainty
    return gap


def _research_gaps(
    person: dict[str, Any],
    facts: list[dict[str, Any]],
    citations: list[dict[str, Any]],
    conflicts: list[dict[str, Any]],
    event_infos: list[dict[str, Any]],
    living: bool | None,
    research_entries: list[dict[str, Any]],
    *,
    include_research_log: bool,
    events_complete: bool = True,
    research_log_complete: bool = True,
    parent_data_complete: bool = True,
    check_parents: bool = True,
) -> tuple[list[dict[str, Any]], bool]:
    gaps: list[dict[str, Any]] = []
    births = [info for info in event_infos if info["type_key"] == "birth"]
    deaths = [info for info in event_infos if info["type_key"] == "death"]
    if not events_complete:
        gaps.append(
            _gap(
                "incomplete_event_data",
                "info",
                message=(
                    "Event data was incomplete; missing-event checks were skipped"
                ),
            )
        )
    else:
        if not births:
            gaps.append(_gap("missing_birth", "high", message="No birth event"))
        if not deaths and living is not True:
            gaps.append(_gap("missing_death", "low", message="No death event"))
    if check_parents:
        if not parent_data_complete:
            gaps.append(
                _gap(
                    "incomplete_parent_data",
                    "info",
                    message=(
                        "Parent data was incomplete; missing-parent checks were skipped"
                    ),
                )
            )
        elif not person.get("parent_family_list"):
            gaps.append(_gap("missing_parents", "medium", message="No parent family"))
    for info in births:
        if not info.get("date_value"):
            gaps.append(
                _gap(
                    "missing_birth_date",
                    "medium",
                    fact_key=info["fact_key"],
                    message="Birth event has no date",
                )
            )
        if not info.get("place_value") and info.get("place_complete", True):
            gaps.append(
                _gap(
                    "missing_birth_place",
                    "low",
                    fact_key=info["fact_key"],
                    message="Birth event has no place",
                )
            )
    for info in deaths:
        if not info.get("date_value"):
            gaps.append(
                _gap(
                    "missing_death_date",
                    "medium",
                    fact_key=info["fact_key"],
                    message="Death event has no date",
                )
            )
        if not info.get("place_value") and info.get("place_complete", True):
            gaps.append(
                _gap(
                    "missing_death_place",
                    "low",
                    fact_key=info["fact_key"],
                    message="Death event has no place",
                )
            )
    for fact in facts:
        if fact["requires_citation"] and fact["evidence_status"] == "uncited":
            gaps.append(
                _gap(
                    "uncited_fact",
                    "medium",
                    fact_key=fact["fact_key"],
                    message=f"Uncited fact: {fact['label']}",
                )
            )
        if fact["evidence_status"] == "cited" and fact["source_count"] == 1:
            gaps.append(
                _gap(
                    "single_source_fact",
                    "info",
                    fact_key=fact["fact_key"],
                    message=f"Single source for fact: {fact['label']}",
                )
            )
        if (
            fact["evidence_status"] == "cited"
            and fact["confidence"] is not None
            and fact["confidence"] <= 1
        ):
            gaps.append(
                _gap(
                    "low_confidence_fact",
                    "info",
                    fact_key=fact["fact_key"],
                    message=f"Low confidence for fact: {fact['label']}",
                )
            )
    for citation in citations:
        source_status = citation.get("source_status")
        if source_status == "truncated":
            # The source exists but was beyond the fetch cap; do not claim
            # the citation has no source.
            continue
        if source_status == "fetched":
            continue
        if source_status is None and citation.get("source"):
            continue
        if not citation.get("source_handle") or not citation.get("source"):
            gaps.append(
                _gap(
                    "citation_without_source",
                    "medium",
                    message=(
                        f"Citation without a source: {citation.get('citation_handle')}"
                    ),
                )
            )
    for conflict in conflicts:
        fact_keys = conflict.get("fact_keys") or []
        certainty = conflict.get("certainty")
        severity = "high" if conflict.get("severity") == "conflict" else "medium"
        gaps.append(
            _gap(
                "conflicting_fact",
                severity,
                fact_key=fact_keys[0] if fact_keys else None,
                message=conflict.get("reason") or "Conflicting evidence",
                certainty=certainty,
            )
        )
    if include_research_log and not research_entries:
        if research_log_complete:
            gaps.append(
                _gap(
                    "no_research_log",
                    "info",
                    message="No research log entries",
                )
            )
        else:
            gaps.append(
                _gap(
                    "no_research_log",
                    "info",
                    message=("Research log entries could not be fully read"),
                    certainty="unknown",
                )
            )
    gaps.sort(
        key=lambda gap: (
            _SEVERITY_ORDER.get(str(gap.get("severity")), 99),
            0 if gap.get("type") == "conflicting_fact" else 1,
        )
    )
    truncated = len(gaps) > MAX_GAPS
    return gaps[:MAX_GAPS], truncated


async def _living_estimate(ctx: Context, handle: str) -> bool | None:
    try:
        payload = await client(ctx).get_json(f"/api/living/{quote(handle, safe='')}")
    except Exception:
        return None
    if isinstance(payload, dict) and isinstance(payload.get("living"), bool):
        return payload["living"]
    return None


_UNSET = object()


async def _build_proof_summary(
    ctx: Context,
    bundle: dict[str, Any],
    *,
    include_family: bool,
    include_inherited: bool = False,
    include_research_log: bool = True,
    living: bool | None | object = _UNSET,
    research: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a proof summary from an already-fetched person bundle.

    ``living`` may be supplied when the caller has already resolved it.
    ``research`` may be supplied with pre-fetched research-log data. The
    response deliberately contains no generated prose or narrative.
    """

    handle = str(bundle["person"].get("handle") or "")
    conflicts = _conflicts_for_group(
        bundle["event_infos"],
        PERSON_CONFLICT_TYPES,
        scope="person",
        family_handle=None,
        citation_map=bundle["citation_map"],
        tolerance_days=0,
        include_inherited=include_inherited,
    )
    if include_family:
        for family in bundle["families"]:
            family_handle = family.get("handle")
            if not isinstance(family_handle, str):
                continue
            infos = [
                info
                for info in bundle["family_event_infos"]
                if info.get("family_handle") == family_handle
            ]
            conflicts.extend(
                _conflicts_for_group(
                    infos,
                    FAMILY_CONFLICT_TYPES,
                    scope="family",
                    family_handle=family_handle,
                    citation_map=bundle["citation_map"],
                    tolerance_days=0,
                    include_inherited=include_inherited,
                )
            )
    if living is _UNSET:
        resolved_living = await _living_estimate(ctx, handle)
    elif living is None or isinstance(living, bool):
        resolved_living = living
    else:
        resolved_living = None
    if research is None:
        if include_research_log:
            research = await _collect_research_entries(
                ctx,
                "person",
                handle,
                include_related=True,
                limit=50,
                include_family=include_family,
            )
        else:
            research = {
                "entries": [],
                "count": 0,
                "malformed": [],
                "notes_scanned": 0,
                "truncated": False,
            }
    next_steps = _dedupe(
        step
        for entry in research["entries"]
        for step in entry.get("next_steps") or []
        if isinstance(step, str) and step
    )
    research_log = {
        "count": research["count"],
        "entries": research["entries"],
        "next_steps": next_steps,
        "malformed": research["malformed"],
        "truncated": research["truncated"],
    }
    gaps, gaps_truncated = _research_gaps(
        bundle["person"],
        bundle["facts"],
        bundle["citations"],
        conflicts,
        bundle["event_infos"],
        resolved_living,
        research["entries"],
        include_research_log=include_research_log,
        events_complete=bundle["events_complete"],
        research_log_complete=(not research["truncated"] and not research["malformed"]),
    )
    bundle_missing = bundle.get("missing", {})
    research_missing = research.get("missing_handles", {})
    missing_handles = {
        key: _dedupe(
            [
                *bundle_missing.get(key, []),
                *research_missing.get(key, []),
            ]
        )
        for key in {*bundle_missing, *research_missing}
    }
    return {
        "person": bundle["person_summary"],
        "living_estimate": resolved_living,
        "facts": bundle["facts"],
        "citations": bundle["citations"],
        "sources": bundle["sources"],
        "notes": bundle["notes"],
        "media": bundle["media"],
        "missing_handles": missing_handles,
        "conflicts": conflicts,
        "research_gaps": gaps,
        "research_log": research_log,
        "totals": {
            "facts": len(bundle["facts"]),
            "citations": len(bundle["citations"]),
            "sources": len(bundle["sources"]),
            "notes": len(bundle["notes"]),
            "media": len(bundle["media"]),
            "conflicts": len(conflicts),
            "research_gaps": len(gaps),
            "research_log_entries": research_log["count"],
        },
        "truncated": bundle["truncated"] or research["truncated"],
        "gaps_truncated": gaps_truncated,
    }


@_privacy_cached
async def gramps_get_proof_summary(
    ctx: Context,
    handle: Handle,
    include_family: bool = True,
    include_notes: bool = True,
    include_media: bool = False,
    include_research_log: bool = True,
    max_citations: Annotated[int, Field(ge=1, le=500)] = 100,
    include_inherited: bool = False,
) -> dict[str, Any]:
    """Assemble a structured proof summary for a person.

    The response contains facts, citations, sources, conflicts, research
    gaps, and research-log entries. It deliberately contains no generated
    prose or narrative summary. ``include_notes`` and ``include_media``
    control whether the corresponding objects are returned.
    """

    bundle = await _person_bundle(
        ctx,
        handle,
        include_family=include_family,
        include_notes=include_notes,
        include_media=include_media,
        max_citations=max_citations,
        include_inherited=include_inherited,
    )
    return await _build_proof_summary(
        ctx,
        bundle,
        include_family=include_family,
        include_inherited=include_inherited,
        include_research_log=include_research_log,
    )


@_privacy_cached
async def filter_bundle_for_server_privacy(
    ctx: Context,
    bundle: dict[str, Any],
    policy: Any,
    *,
    include_family: bool = True,
    strict: bool = False,
    budget: Any | None = None,
) -> dict[str, Any]:
    """Apply the shared bundle-level privacy filter to evidence output."""

    from .privacy_bundles import filter_bundle_for_privacy

    return await filter_bundle_for_privacy(
        ctx,
        bundle,
        policy,
        include_family=include_family,
        strict=strict,
        budget=budget,
    )


EVIDENCE_TOOLS = [
    gramps_get_person_evidence,
    gramps_get_fact_evidence,
    gramps_find_evidence_conflicts,
    gramps_get_research_log,
    gramps_list_research_logs,
    gramps_get_proof_summary,
]

EVIDENCE_TITLES = {
    "gramps_get_person_evidence": "Get a person's evidence",
    "gramps_get_fact_evidence": "Get evidence for a fact",
    "gramps_find_evidence_conflicts": "Find evidence conflicts",
    "gramps_get_research_log": "Get an object's research log",
    "gramps_list_research_logs": "List research logs",
    "gramps_get_proof_summary": "Get a proof summary",
}

from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Any, Iterator, Literal, Mapping
from urllib.parse import quote

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from .client import GrampsApiError
from .extras_read import _download, _params
from .reporting import build_report_options, generate_report
from .shared import (
    OBJECT_PATHS,
    GrampsId,
    Handle,
    ObjectType,
    Page,
    PageSize,
    client,
)

LivingMode = Literal[
    "exclude_all",
    "full_name_only",
    "last_name_only",
    "initials",
    "replace_complete_name",
    "include_all",
]

PRIVATE_NAME = "Private"
LIVING_NAME = "[Living]"
INITIALS_WARNING = (
    "living='initials' is not supported by the Gramps API; "
    "using ReplaceCompleteName instead."
)

EXPORT_LIVING_MODES: dict[str, str] = {
    "exclude_all": "ExcludeAll",
    "full_name_only": "FullNameOnly",
    "last_name_only": "LastNameOnly",
    "replace_complete_name": "ReplaceCompleteName",
    "include_all": "IncludeAll",
}
REPORT_LIVING_MODES: dict[str, str] = {
    "exclude_all": "0",
    "last_name_only": "1",
    "full_name_only": "2",
    "replace_complete_name": "3",
    "include_all": "99",
}

EXPORT_FORBIDDEN_OPTIONS = frozenset(
    {
        "private",
        "living",
        "years_after_death",
        "sequence",
        "current_year",
        "incl_private",
        "living_people",
        "years_past_death",
    }
)
REPORT_FORBIDDEN_OPTIONS = frozenset(
    {
        "incl_private",
        "living_people",
        "years_past_death",
        "years_after_death",
        "private",
    }
)
REQUIRED_REPORT_PRIVACY_OPTIONS = (
    "incl_private",
    "living_people",
    "years_past_death",
)

MAX_LIVING_PREFETCH = 200


@dataclass(frozen=True, slots=True)
class LivingFacts:
    """Cacheable raw answer from the living endpoints.

    Policy (grace period, living mode) is applied separately so one raw
    lookup can serve every subscription/policy in an operation.
    """

    known: bool
    living: bool | None
    death_year: int | None = None
    death_checked: bool = False


@dataclass
class PrivacyOperationCache:
    """Per-operation memo for raw living facts and reference privacy."""

    living: dict[str, LivingFacts] = field(default_factory=dict)
    private_refs: dict[tuple[str, str], bool] = field(default_factory=dict)
    event_origins: dict[str, tuple[set[str], bool]] = field(default_factory=dict)
    records: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    missing_records: dict[str, set[str]] = field(default_factory=dict)


_PRIVACY_CACHE: ContextVar[PrivacyOperationCache | None] = ContextVar(
    "gramps_mcp_privacy_cache", default=None
)


@contextmanager
def privacy_cache_scope() -> Iterator[PrivacyOperationCache]:
    """Open a reentrant per-operation privacy cache.

    Tool calls and benchmark scenarios enter this scope at their public
    boundary; nested evidence/privacy helpers share the same raw lookups.
    """

    existing = _PRIVACY_CACHE.get()
    if existing is not None:
        yield existing
        return
    cache = PrivacyOperationCache()
    token = _PRIVACY_CACHE.set(cache)
    try:
        yield cache
    finally:
        _PRIVACY_CACHE.reset(token)


def current_privacy_cache() -> PrivacyOperationCache | None:
    return _PRIVACY_CACHE.get()


class PrivacyPolicy(BaseModel):
    """Controls how private and living-person data is shared."""

    include_private: bool = False
    living: LivingMode = "exclude_all"
    years_after_death: int = Field(default=0, ge=0, le=100)


def _coerce_policy(
    policy: PrivacyPolicy | Mapping[str, Any] | None,
) -> PrivacyPolicy:
    if policy is None:
        return PrivacyPolicy()
    if isinstance(policy, PrivacyPolicy):
        return policy
    return PrivacyPolicy.model_validate(policy)


def _reject_option_overrides(
    options: dict[str, Any] | None,
    forbidden: frozenset[str],
    *,
    kind: str,
) -> None:
    conflicts = sorted(set(options or {}) & forbidden)
    if conflicts:
        raise ToolError(
            f"{kind} options cannot override privacy-controlled setting(s): "
            f"{', '.join(conflicts)}. Set them through the policy argument."
        )


def export_policy_params(policy: PrivacyPolicy) -> tuple[dict[str, Any], list[str]]:
    """Map a policy to Gramps export query parameters."""

    warnings: list[str] = []
    if policy.living == "initials":
        warnings.append(INITIALS_WARNING)
        living = EXPORT_LIVING_MODES["replace_complete_name"]
    else:
        living = EXPORT_LIVING_MODES[policy.living]
    return (
        {
            "private": not policy.include_private,
            "living": living,
            "years_after_death": policy.years_after_death,
        },
        warnings,
    )


def report_policy_options(policy: PrivacyPolicy) -> tuple[dict[str, str], list[str]]:
    """Map a policy to Gramps report option strings."""

    warnings: list[str] = []
    if policy.living == "initials":
        warnings.append(INITIALS_WARNING)
        living_people = REPORT_LIVING_MODES["replace_complete_name"]
    else:
        living_people = REPORT_LIVING_MODES[policy.living]
    return (
        {
            "incl_private": "True" if policy.include_private else "False",
            "living_people": living_people,
            "years_past_death": str(policy.years_after_death),
        },
        warnings,
    )


def _clean_nested(value: Any, include_private: bool) -> Any:
    """Recursively drop private dictionaries that appear inside lists."""

    if isinstance(value, dict):
        return {
            key: _clean_nested(item, include_private) for key, item in value.items()
        }
    if isinstance(value, list):
        cleaned = []
        for item in value:
            if (
                not include_private
                and isinstance(item, dict)
                and item.get("private") is True
            ):
                continue
            cleaned.append(_clean_nested(item, include_private))
        return cleaned
    return value


_REFERENCE_LIST_FIELDS = {
    "note_list": "note",
    "citation_list": "citation",
    "tag_list": "tag",
    "family_list": "family",
    "parent_family_list": "family",
    "event_ref_list": "event",
    "person_ref_list": "person",
    "child_ref_list": "person",
    "media_list": "media",
    "reporef_list": "repository",
    "placeref_list": "place",
}
_SINGLE_REFERENCE_FIELDS = {
    "source_handle": "source",
    "father_handle": "person",
    "mother_handle": "person",
    "place": "place",
}


def _collect_references(value: Any, refs: dict[str, set[str]]) -> None:
    """Collect referenced handles by object type from a record."""

    if isinstance(value, dict):
        for key, item in value.items():
            if key in _REFERENCE_LIST_FIELDS:
                object_type = _REFERENCE_LIST_FIELDS[key]
                entries = item if isinstance(item, list) else [item]
                for entry in entries:
                    if isinstance(entry, str):
                        if entry:
                            refs.setdefault(object_type, set()).add(entry)
                    elif isinstance(entry, dict):
                        ref = entry.get("ref")
                        if isinstance(ref, str) and ref:
                            refs.setdefault(object_type, set()).add(ref)
                        _collect_references(entry, refs)
            elif key in _SINGLE_REFERENCE_FIELDS:
                if isinstance(item, str) and item:
                    refs.setdefault(_SINGLE_REFERENCE_FIELDS[key], set()).add(item)
            else:
                _collect_references(item, refs)
    elif isinstance(value, list):
        for item in value:
            _collect_references(item, refs)


def _strip_private_references(
    value: Any,
    private_handles: set[str],
    *,
    preserve_family: bool = False,
) -> Any:
    """Remove references to private or unresolvable target handles."""

    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if key in _REFERENCE_LIST_FIELDS:
                # Family references are filtered like any other reference;
                # public family structure (the list itself) is retained.
                if isinstance(item, list):
                    filtered = []
                    for entry in item:
                        if isinstance(entry, str):
                            if entry not in private_handles:
                                filtered.append(entry)
                        elif isinstance(entry, dict):
                            ref = entry.get("ref")
                            if isinstance(ref, str) and ref in private_handles:
                                continue
                            filtered.append(
                                _strip_private_references(
                                    entry,
                                    private_handles,
                                    preserve_family=preserve_family,
                                )
                            )
                        else:
                            filtered.append(entry)
                    result[key] = filtered
                else:
                    result[key] = _strip_private_references(
                        item,
                        private_handles,
                        preserve_family=preserve_family,
                    )
            elif key in _SINGLE_REFERENCE_FIELDS and isinstance(item, str):
                if item not in private_handles:
                    result[key] = item
            else:
                result[key] = _strip_private_references(
                    item,
                    private_handles,
                    preserve_family=preserve_family,
                )
        return result
    if isinstance(value, list):
        return [
            _strip_private_references(
                item, private_handles, preserve_family=preserve_family
            )
            for item in value
        ]
    return value


def _chunks(values: list[str], size: int) -> list[list[str]]:
    return [values[index : index + size] for index in range(0, len(values), size)]


def _private_record_handles(
    records: list[dict[str, Any]], policy: PrivacyPolicy
) -> set[str]:
    if policy.include_private:
        return set()
    return {
        handle
        for record in records
        if record.get("private") is True
        for handle in [record.get("handle")]
        if isinstance(handle, str) and handle
    }


private_record_handles = _private_record_handles


async def _resolve_private_references(
    ctx: Context,
    records: list[dict[str, Any]],
    policy: PrivacyPolicy,
) -> set[str]:
    """Resolve referenced records and return handles to remove.

    References are removed when their target is private or when its privacy
    cannot be determined (fail closed).  List lookups are chunked and missing
    handles are resolved with one deduplicated batch; results are memoized
    for the current operation so repeated bundle/privacy passes do not repeat
    the same reference lookups.
    """

    if policy.include_private:
        return set()
    refs: dict[str, set[str]] = {}
    for record in records:
        _collect_references(record, refs)
    cache = current_privacy_cache()
    private_handles: set[str] = set()
    pending: dict[str, list[str]] = {}
    shared_records = cache.records if cache is not None else {}
    for object_type, handles in refs.items():
        if object_type not in OBJECT_PATHS:
            continue
        for handle in sorted(handles):
            key = (object_type, handle)
            if cache is not None and key in cache.private_refs:
                if cache.private_refs[key]:
                    private_handles.add(handle)
                continue
            cached_record = shared_records.get(object_type, {}).get(handle)
            if cached_record is not None:
                is_private = cached_record.get("private") is True
                if cache is not None:
                    cache.private_refs[key] = is_private
                if is_private:
                    private_handles.add(handle)
                continue
            if cache is not None and handle in cache.missing_records.get(
                object_type, set()
            ):
                cache.private_refs[key] = True
                private_handles.add(handle)
                continue
            pending.setdefault(object_type, []).append(handle)

    fallback: list[tuple[str, str]] = []
    for object_type, pending_handles in pending.items():
        path = OBJECT_PATHS[object_type]
        for chunk in _chunks(pending_handles, 100):
            found: set[str] = set()
            try:
                payload = await client(ctx).get_list(
                    f"/api/{path}/",
                    params={
                        "handles": ",".join(chunk),
                        "keys": "handle,private",
                        "page": 1,
                        "pagesize": len(chunk),
                        "strip": "true",
                    },
                )
            except Exception:
                payload = None
            for item in (payload or {}).get("items") or []:
                if not isinstance(item, dict):
                    continue
                item_handle = item.get("handle")
                if isinstance(item_handle, str) and item_handle:
                    found.add(item_handle)
                    is_private = item.get("private") is True
                    if cache is not None:
                        cache.private_refs[(object_type, item_handle)] = is_private
                    if is_private:
                        private_handles.add(item_handle)
            fallback.extend(
                (object_type, handle) for handle in chunk if handle not in found
            )

    if fallback and cache is not None:
        remaining_fallback: list[tuple[str, str]] = []
        for object_type, handle in fallback:
            if handle in cache.missing_records.get(object_type, set()):
                cache.private_refs[(object_type, handle)] = True
                private_handles.add(handle)
            else:
                remaining_fallback.append((object_type, handle))
        fallback = remaining_fallback

    if fallback:
        requests = [
            (
                f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}",
                {"keys": "handle,private", "strip": "true"},
            )
            for object_type, handle in fallback
        ]
        results: list[Any] = []
        if hasattr(client(ctx), "get_many_json"):
            results = await client(ctx).get_many_json(requests)
        else:  # pragma: no cover - compatibility with minimal test doubles
            for path, params in requests:
                try:
                    results.append(
                        type(
                            "Result",
                            (),
                            {
                                "ok": True,
                                "data": await client(ctx).get_json(path, params=params),
                            },
                        )()
                    )
                except Exception:
                    results.append(type("Result", (), {"ok": False, "data": None})())
        for (object_type, handle), result in zip(fallback, results):
            item = getattr(result, "data", None)
            ok = bool(getattr(result, "ok", False))
            is_private = not ok or not isinstance(item, dict)
            if isinstance(item, dict) and item.get("private") is True:
                is_private = True
            if cache is not None:
                cache.private_refs[(object_type, handle)] = is_private
                if not ok or not isinstance(item, dict):
                    cache.missing_records.setdefault(object_type, set()).add(handle)
            if is_private:
                private_handles.add(handle)
    return private_handles


resolve_private_references = _resolve_private_references


def _count_private_entries(value: Any) -> int:
    """Count private dictionaries nested inside lists."""

    count = 0
    if isinstance(value, dict):
        for item in value.values():
            count += _count_private_entries(item)
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, dict) and item.get("private") is True:
                count += 1
            else:
                count += _count_private_entries(item)
    return count


def _count_private_references(value: Any, private_handles: set[str]) -> int:
    """Count references that point at private or unresolvable records."""

    count = 0
    if isinstance(value, dict):
        for key, item in value.items():
            if key in _REFERENCE_LIST_FIELDS:
                if not isinstance(item, list):
                    count += _count_private_references(item, private_handles)
                    continue
                for entry in item:
                    if isinstance(entry, str):
                        if entry in private_handles:
                            count += 1
                    elif isinstance(entry, dict):
                        ref = entry.get("ref")
                        if isinstance(ref, str) and ref in private_handles:
                            count += 1
                        else:
                            count += _count_private_references(entry, private_handles)
            elif key in _SINGLE_REFERENCE_FIELDS and isinstance(item, str):
                if item in private_handles:
                    count += 1
            else:
                count += _count_private_references(item, private_handles)
    elif isinstance(value, list):
        for item in value:
            count += _count_private_references(item, private_handles)
    return count


def _name_shell(
    name: dict[str, Any], *, include_group_as: bool = True
) -> dict[str, Any]:
    keys = ["sort_as", "display_as", "type"]
    if include_group_as:
        keys.insert(0, "group_as")
    return {key: deepcopy(name[key]) for key in keys if key in name}


def _private_name() -> dict[str, Any]:
    return {"first_name": "", "surname_list": [{"surname": PRIVATE_NAME}]}


def _initials(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(
        f"{token[0].upper()}."
        for token in value.split()
        if token and token[0].isalnum()
    )


def _surname_initials(name: dict[str, Any]) -> list[dict[str, Any]]:
    surnames = []
    for surname in name.get("surname_list") or []:
        if not isinstance(surname, dict):
            continue
        text = " ".join(
            str(surname.get(key) or "") for key in ("prefix", "surname", "connector")
        ).strip()
        surnames.append({"surname": _initials(text)})
    return surnames


def _living_surnames(name: dict[str, Any]) -> list[dict[str, Any]]:
    surnames = []
    for surname in name.get("surname_list") or []:
        if not isinstance(surname, dict):
            continue
        cleaned = deepcopy(surname)
        origin = cleaned.get("origintype")
        if isinstance(origin, dict):
            origin = origin.get("value")
        if origin in {5, 6} or (
            isinstance(origin, str)
            and origin.strip().lower() in {"patronymic", "matronymic"}
        ):
            cleaned["surname"] = LIVING_NAME
        surnames.append(cleaned)
    return surnames


def _redact_name(
    name: dict[str, Any] | None,
    mode: str,
    *,
    name_is_private: bool,
) -> dict[str, Any]:
    base = _private_name() if name_is_private else deepcopy(name or {})
    if mode in {"include_all", "full_name_only"}:
        return base
    if mode == "last_name_only":
        return {
            **_name_shell(base),
            "first_name": LIVING_NAME,
            "surname_list": _living_surnames(base),
        }
    if mode == "initials":
        return {
            **_name_shell(base, include_group_as=False),
            "first_name": _initials(base.get("first_name")),
            "surname_list": _surname_initials(base),
        }
    if mode == "replace_complete_name":
        return {
            **_name_shell(base, include_group_as=False),
            "first_name": LIVING_NAME,
            "surname_list": [{"surname": LIVING_NAME}],
        }
    return base


def _primary_name_is_private(person: dict[str, Any]) -> bool:
    name = person.get("primary_name")
    return isinstance(name, dict) and name.get("private") is True


def _redact_person(
    person: dict[str, Any],
    policy: PrivacyPolicy,
    *,
    living: bool | None,
) -> dict[str, Any] | None:
    name = person.get("primary_name")
    name_is_private = _primary_name_is_private(person) and not policy.include_private

    if policy.living == "include_all":
        if name_is_private:
            person["primary_name"] = _private_name()
        return person

    # Unknown living status fails closed: treat the person as living.
    is_living = True if living is None else living
    if not is_living:
        if name_is_private:
            person["primary_name"] = _private_name()
        return person

    if policy.living == "exclude_all":
        return None

    restricted: dict[str, Any] = {}
    for key in ("handle", "gramps_id", "gender"):
        if key in person:
            restricted[key] = deepcopy(person[key])
    for key in ("family_list", "parent_family_list"):
        restricted[key] = deepcopy(person.get(key) or [])
    restricted["primary_name"] = _redact_name(
        name if isinstance(name, dict) else None,
        policy.living,
        name_is_private=name_is_private,
    )
    return restricted


def redact_record(
    record: dict[str, Any],
    object_type: str,
    policy: PrivacyPolicy,
    *,
    living: bool | None = None,
    private_handles: set[str] | None = None,
    preserve_family_refs: bool = False,
) -> dict[str, Any] | None:
    """Return a redacted copy of a Gramps record, or None if it is omitted.

    ``private_handles`` optionally supplies referenced handles already known
    to be private so references to them can be removed.
    """

    if not policy.include_private and record.get("private") is True:
        return None
    cleaned = _clean_nested(record, policy.include_private)
    if object_type == "person":
        redacted = _redact_person(cleaned, policy, living=living)
    else:
        redacted = cleaned
    if redacted is not None and private_handles:
        redacted = _strip_private_references(
            redacted,
            private_handles,
            preserve_family=preserve_family_refs,
        )
    return redacted


_ISO_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


def _death_year(payload: Any) -> int | None:
    """Return the year from a strict ISO death date, or None.

    The living-dates endpoint is asked for ``date_format=0`` (ISO
    ``YYYY-MM-DD``). Anything else means Gramps could not provide an exact
    date, so the post-death grace period fails closed.
    """

    if not isinstance(payload, dict):
        return None
    death = payload.get("death")
    if not isinstance(death, str):
        return None
    match = _ISO_DATE.fullmatch(death.strip())
    if not match:
        return None
    year, month, day = (int(part) for part in match.groups())
    try:
        datetime(year, month, day)
    except ValueError:
        return None
    return year


def _current_year() -> int:
    return datetime.now().year


async def _fetch_living_facts(ctx: Context, handle: str) -> LivingFacts:
    """Fetch the raw ``/living`` answer without applying any policy."""

    try:
        payload = await client(ctx).get_json(f"/api/living/{quote(handle, safe='')}")
    except Exception:
        return LivingFacts(known=False, living=None)
    value = payload.get("living") if isinstance(payload, dict) else None
    if not isinstance(value, bool):
        return LivingFacts(known=False, living=None)
    return LivingFacts(known=True, living=value)


async def _fetch_death_year(ctx: Context, handle: str) -> int | None:
    try:
        dates = await client(ctx).get_json(
            f"/api/living/{quote(handle, safe='')}/dates",
            params={"date_format": 0},
        )
    except Exception:
        return None
    return _death_year(dates)


async def prime_living(
    ctx: Context, handles: Any, *, limit: int = MAX_LIVING_PREFETCH
) -> None:
    """Prefetch raw living answers for distinct handles in one batch.

    Only successful answers are cached; failures are retried by the normal
    fail-closed path.  The prefetch is bounded so a large page cannot create
    an unbounded burst of requests.
    """

    cache = current_privacy_cache()
    if cache is None:
        return
    ordered = [
        handle
        for handle in dict.fromkeys(
            handle for handle in handles if isinstance(handle, str) and handle
        )
        if handle not in cache.living
    ][: max(0, int(limit))]
    if not ordered:
        return
    requests = [(f"/api/living/{quote(handle, safe='')}", None) for handle in ordered]
    if not hasattr(client(ctx), "get_many_json"):
        return
    results = await client(ctx).get_many_json(requests)
    for handle, result in zip(ordered, results):
        if not getattr(result, "ok", False):
            continue
        payload = getattr(result, "data", None)
        value = payload.get("living") if isinstance(payload, dict) else None
        if isinstance(value, bool):
            cache.living[handle] = LivingFacts(known=True, living=value)


async def resolve_living_status(
    ctx: Context,
    handle: str,
    policy: PrivacyPolicy,
) -> tuple[bool | None, dict[str, Any]]:
    """Resolve living status, failing closed when the API cannot answer.

    Returns (living, info). ``living`` is None when the status is unknown.
    When a post-death grace period is configured, the estimated death date is
    consulted; an unknown or unparseable death date is treated as living.

    Raw endpoint answers are cached per operation; the policy is applied to
    those facts on every call, so different subscription policies can share
    the same network lookups.
    """

    cache = current_privacy_cache()
    facts = cache.living.get(handle) if cache is not None else None
    if facts is None:
        facts = await _fetch_living_facts(ctx, handle)
        if cache is not None and facts.known:
            cache.living[handle] = facts
    info: dict[str, Any] = {
        "living": facts.living if facts.known else None,
        "known": facts.known,
        "death_year": None,
    }
    if not facts.known:
        return None, info
    if facts.living:
        return True, info
    if policy.years_after_death <= 0:
        return False, info

    if not facts.death_checked:
        death_year = await _fetch_death_year(ctx, handle)
        facts = LivingFacts(
            known=True,
            living=False,
            death_year=death_year,
            death_checked=True,
        )
        if cache is not None and death_year is not None:
            cache.living[handle] = facts
    info["death_year"] = facts.death_year
    if facts.death_year is None:
        info.update({"living": None, "known": False})
        return None, info
    protected = facts.death_year + policy.years_after_death >= _current_year()
    info["living"] = protected
    return protected, info


async def _living_for_record(
    ctx: Context,
    object_type: str,
    record: dict[str, Any],
    policy: PrivacyPolicy,
) -> tuple[bool | None, dict[str, Any] | None]:
    if object_type != "person" or policy.living == "include_all":
        return None, None
    if not policy.include_private and record.get("private") is True:
        return None, None
    return await resolve_living_status(ctx, str(record.get("handle") or ""), policy)


def classify_redaction(
    private_record: bool,
    redacted_record: dict[str, Any] | None,
    living_restricted: bool,
    private_name: bool,
    private_entries: int,
    private_references: int,
) -> str:
    """Classify how a privacy policy changes a record.

    Returns one of ``omit_private``, ``omit_living``, ``restrict_living``,
    ``replace_private_name``, ``remove_private_entries``,
    ``remove_private_references``, or ``include``.
    """

    if private_record:
        return "omit_private"
    if redacted_record is None:
        return "omit_living"
    if living_restricted:
        return "restrict_living"
    if private_name:
        return "replace_private_name"
    if private_entries:
        return "remove_private_entries"
    if private_references:
        return "remove_private_references"
    return "include"


async def gramps_get_privacy_summary(
    ctx: Context,
    object_type: ObjectType,
    handle: Handle,
    policy: PrivacyPolicy | None = None,
) -> dict[str, Any]:
    """Summarize how a privacy policy applies to one Gramps record."""

    with privacy_cache_scope():
        policy = _coerce_policy(policy)
        path = f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}"
        payload = await client(ctx).get_json(path, params={"strip": "true"})
        if not isinstance(payload, dict):
            raise ToolError("Gramps returned an unexpected record shape")

        living: bool | None = None
        living_info: dict[str, Any] | None = None
        if object_type == "person":
            living, living_info = await resolve_living_status(ctx, handle, policy)
        private_record = payload.get("private") is True and not policy.include_private
        private_name = (
            object_type == "person"
            and _primary_name_is_private(payload)
            and not policy.include_private
        )
        private_entries = (
            0 if policy.include_private else _count_private_entries(payload)
        )
        living_restricted = (
            object_type == "person"
            and policy.living != "include_all"
            and living is not False
        )
        private_handles = (
            set()
            if private_record
            else await _resolve_private_references(ctx, [payload], policy)
        )
        private_references = (
            0 if private_record else _count_private_references(payload, private_handles)
        )
        preserve_family = (
            object_type == "person"
            and policy.living != "include_all"
            and living is not False
        )
        redacted_record = redact_record(
            payload,
            object_type,
            policy,
            living=living,
            private_handles=private_handles,
            preserve_family_refs=preserve_family,
        )
        would_redact = redacted_record != payload
        action = classify_redaction(
            private_record=private_record,
            redacted_record=redacted_record,
            living_restricted=living_restricted,
            private_name=private_name,
            private_entries=private_entries,
            private_references=private_references,
        )
        return {
            "object_type": object_type,
            "handle": handle,
            "gramps_id": payload.get("gramps_id"),
            "policy": policy.model_dump(),
            "private": payload.get("private") is True,
            "private_record": private_record,
            "private_name": private_name,
            "private_entries": private_entries,
            "private_references": private_references,
            "private_reference_count": private_references,
            "living": living,
            "living_known": living is not None,
            "living_restricted": living_restricted,
            "would_redact": would_redact,
            "redacted": would_redact,
            "excluded": action in {"omit_private", "omit_living"},
            "restricted": action
            in {
                "restrict_living",
                "replace_private_name",
                "remove_private_entries",
                "remove_private_references",
            },
            "action": action,
            "redacted_record": redacted_record,
            "warnings": [],
        }


async def gramps_preview_redaction(
    ctx: Context,
    policy: PrivacyPolicy | None = None,
    object_types: list[ObjectType] | None = None,
    limit: Annotated[int, Field(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """Preview local redaction across a sample of records."""

    with privacy_cache_scope():
        policy = _coerce_policy(policy)
        selected = object_types if object_types is not None else ["person"]
        counts: dict[str, dict[str, int]] = {}
        items: list[dict[str, Any]] = []
        unknown_living = 0
        records_by_type: dict[str, list[dict[str, Any]]] = {}
        for object_type in selected:
            payload = await client(ctx).get_list(
                f"/api/{OBJECT_PATHS[object_type]}/",
                params={"page": 1, "pagesize": limit, "strip": "true"},
            )
            records_by_type[object_type] = [
                record
                for record in (payload.get("items") or [])
                if isinstance(record, dict)
            ]
        all_records = [
            record for records in records_by_type.values() for record in records
        ]
        private_handles = _private_record_handles(all_records, policy)
        private_handles |= await _resolve_private_references(ctx, all_records, policy)
        if "person" in records_by_type and policy.living != "include_all":
            await prime_living(
                ctx,
                [
                    record.get("handle")
                    for record in records_by_type["person"]
                    if isinstance(record.get("handle"), str)
                    and (policy.include_private or record.get("private") is not True)
                ],
            )
        for object_type in selected:
            type_counts = {
                "fetched": 0,
                "included": 0,
                "omitted": 0,
                "redacted": 0,
            }
            for record in records_by_type[object_type]:
                type_counts["fetched"] += 1
                living, living_info = await _living_for_record(
                    ctx, object_type, record, policy
                )
                if living_info is not None and living is None:
                    unknown_living += 1
                preserve_family = (
                    object_type == "person"
                    and policy.living != "include_all"
                    and living is not False
                )
                redacted = redact_record(
                    record,
                    object_type,
                    policy,
                    living=living,
                    private_handles=private_handles,
                    preserve_family_refs=preserve_family,
                )
                if redacted is None:
                    type_counts["omitted"] += 1
                    continue
                if redacted != record:
                    type_counts["redacted"] += 1
                type_counts["included"] += 1
                items.append({"object_type": object_type, "record": redacted})
            counts[object_type] = type_counts
        return {
            "policy": policy.model_dump(),
            "object_types": selected,
            "limit": limit,
            "counts": counts,
            "count": len(items),
            "total": sum(item["fetched"] for item in counts.values()),
            "omitted": sum(item["omitted"] for item in counts.values()),
            "redacted": sum(item["redacted"] for item in counts.values()),
            "unknown_living": unknown_living,
            "items": items,
            "warnings": [],
        }


async def gramps_export_tree_redacted(
    ctx: Context,
    extension: Annotated[
        str, Field(min_length=1, max_length=20, pattern=r"^[a-z0-9]+$")
    ] = "ged",
    policy: PrivacyPolicy | None = None,
    person: Annotated[str | None, Field(max_length=200)] = None,
    gramps_id: GrampsId | None = None,
    handle: Handle | None = None,
    options: dict[str, Any] | None = None,
    background: bool = False,
) -> dict[str, Any]:
    """Export the tree with private and living-person data filtered."""

    policy = _coerce_policy(policy)
    _reject_option_overrides(options, EXPORT_FORBIDDEN_OPTIONS, kind="Export")
    privacy_params, warnings = export_policy_params(policy)
    params = _params(**(options or {}))
    if person is not None:
        params["person"] = person
    if gramps_id is not None:
        params["gramps_id"] = gramps_id
    if handle is not None:
        params["handle"] = handle
    params.update(privacy_params)
    if extension in {"ged", "csv", "json", "xml", "txt"}:
        # Gramps Web otherwise gzips some text exports (notably XML), which
        # would be decoded as replacement characters by the text response
        # path. Keep the payload readable.
        params["compress"] = False

    path = f"/api/exporters/{quote(extension, safe='')}/file"
    if background:
        await ctx.report_progress(0, 1, "Starting redacted export")
        payload = await client(ctx).post_json(path, params=params)
        await ctx.report_progress(1, 1, "Export task started")
        return {
            "extension": extension,
            "policy": policy.model_dump(),
            "applied": privacy_params,
            "warnings": warnings,
            "warning": warnings[0] if warnings else None,
            "task": payload,
        }
    await ctx.report_progress(0, 1, "Exporting redacted tree")
    result = await _download(
        ctx,
        path,
        params=params,
        force_text=extension in {"ged", "csv", "json", "xml", "txt"},
        filename=f"gramps-export-redacted.{extension}",
    )
    await ctx.report_progress(1, 1, "Export complete")
    return {
        "extension": extension,
        "policy": policy.model_dump(),
        "applied": privacy_params,
        "warnings": warnings,
        "warning": warnings[0] if warnings else None,
        **result,
    }


async def gramps_generate_report_redacted(
    ctx: Context,
    report_id: Annotated[
        str,
        Field(
            min_length=1,
            max_length=80,
            pattern=r"^[a-z0-9_]+$",
            description="Report ID from gramps_list_reports, e.g. ancestor_report.",
        ),
    ],
    output_format: Literal["txt", "html", "tex", "pdf", "odt", "rtf", "ps"] = "txt",
    policy: PrivacyPolicy | None = None,
    person_gramps_id: GrampsId | None = None,
    generations: Annotated[int | None, Field(ge=1, le=20)] = None,
    options: Annotated[
        dict[str, Any] | None,
        Field(
            description=(
                "Additional report options from options_help. Privacy options "
                "are controlled by policy and cannot be overridden."
            )
        ),
    ] = None,
    background: Annotated[
        bool,
        Field(description="Start a background report task instead of waiting."),
    ] = False,
) -> dict[str, Any]:
    """Generate a report with private and living-person data filtered.

    The report's option schema is checked first. If it does not expose the
    privacy controls needed to enforce the policy, no report is generated.
    """

    policy = _coerce_policy(policy)
    _reject_option_overrides(options, REPORT_FORBIDDEN_OPTIONS, kind="Report")

    metadata = await client(ctx).get_json(
        f"/api/reports/{quote(report_id, safe='')}",
        params={"include_help": "true"},
    )
    options_dict = metadata.get("options_dict") if isinstance(metadata, dict) else None
    if not isinstance(options_dict, dict):
        raise ToolError(
            f"Report '{report_id}' does not expose options_dict; "
            "cannot verify its privacy controls."
        )
    missing = [
        key for key in REQUIRED_REPORT_PRIVACY_OPTIONS if key not in options_dict
    ]
    if missing:
        raise ToolError(
            f"Report '{report_id}' does not support required privacy option(s): "
            f"{', '.join(missing)}."
        )

    report_options = build_report_options(
        report_id,
        output_format,
        person_gramps_id,
        generations,
        options,
    )
    privacy_options, warnings = report_policy_options(policy)
    report_options.update(privacy_options)
    try:
        result = await generate_report(
            ctx,
            report_id,
            output_format,
            report_options,
            background,
        )
    except GrampsApiError as exc:
        if exc.status_code not in {400, 422} or policy.living == "exclude_all":
            raise
        retry_options = dict(report_options)
        retry_options["living_people"] = REPORT_LIVING_MODES["exclude_all"]
        warnings.append(
            "The report rejected "
            f"living_people='{privacy_options['living_people']}'; "
            "retried with living_people='0' (ExcludeAll)."
        )
        result = await generate_report(
            ctx,
            report_id,
            output_format,
            retry_options,
            background,
        )
        privacy_options = {
            **privacy_options,
            "living_people": REPORT_LIVING_MODES["exclude_all"],
        }
    return {
        **result,
        "policy": policy.model_dump(),
        "applied": privacy_options,
        "warnings": warnings,
        "warning": warnings[0] if warnings else None,
    }


async def gramps_get_redacted_records(
    ctx: Context,
    object_type: ObjectType,
    handles: list[Handle] | None = None,
    page: Page = 1,
    pagesize: PageSize = 50,
    policy: PrivacyPolicy | None = None,
) -> dict[str, Any]:
    """Fetch records and apply private/living-person redaction locally."""

    with privacy_cache_scope():
        policy = _coerce_policy(policy)
        path = f"/api/{OBJECT_PATHS[object_type]}/"
        if handles is not None:
            from .evidence import FetchBatcher

            batcher = FetchBatcher(ctx)
            records, _truncated, missing = await batcher.fetch(
                object_type, handles, max(len(handles), 1)
            )
            if missing:
                raise ToolError(f"Could not read {object_type} {missing[0]}")
            total: int | None = len(records)
        else:
            payload = await client(ctx).get_list(
                path,
                params={"page": page, "pagesize": pagesize, "strip": "true"},
            )
            records = [
                item for item in (payload.get("items") or []) if isinstance(item, dict)
            ]
            total = payload.get("total")

        private_handles = _private_record_handles(records, policy)
        private_handles |= await _resolve_private_references(ctx, records, policy)
        if object_type == "person" and policy.living != "include_all":
            await prime_living(
                ctx,
                [
                    record.get("handle")
                    for record in records
                    if isinstance(record.get("handle"), str)
                    and (policy.include_private or record.get("private") is not True)
                ],
            )

        items: list[dict[str, Any]] = []
        omitted = 0
        redacted_count = 0
        unknown_living = 0
        for record in records:
            living, living_info = await _living_for_record(
                ctx, object_type, record, policy
            )
            if living_info is not None and living is None:
                unknown_living += 1
            preserve_family = (
                object_type == "person"
                and policy.living != "include_all"
                and living is not False
            )
            redacted = redact_record(
                record,
                object_type,
                policy,
                living=living,
                private_handles=private_handles,
                preserve_family_refs=preserve_family,
            )
            if redacted is None:
                omitted += 1
                continue
            if redacted != record:
                redacted_count += 1
            items.append(redacted)
        return {
            "object_type": object_type,
            "page": page,
            "pagesize": pagesize,
            "count": len(items),
            "total": total,
            "omitted": omitted,
            "redacted": redacted_count,
            "unknown_living": unknown_living,
            "policy": policy.model_dump(),
            "items": items,
            "warnings": [],
        }


PRIVACY_TOOLS = [
    gramps_get_privacy_summary,
    gramps_preview_redaction,
    gramps_export_tree_redacted,
    gramps_generate_report_redacted,
    gramps_get_redacted_records,
]

PRIVACY_TITLES = {
    "gramps_get_privacy_summary": "Summarize record privacy",
    "gramps_preview_redaction": "Preview privacy redaction",
    "gramps_export_tree_redacted": "Export a redacted tree",
    "gramps_generate_report_redacted": "Generate a redacted report",
    "gramps_get_redacted_records": "Get redacted records",
}

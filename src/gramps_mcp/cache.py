from __future__ import annotations

import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Mapping

import httpx

from .telemetry import NullTelemetry, Telemetry

CACHEABLE_HEADERS = frozenset(
    {
        "cache-control",
        "content-type",
        "content-disposition",
        "content-language",
        "date",
        "etag",
        "expires",
        "last-modified",
        "vary",
        "x-total-count",
    }
)

_SAFE_POST_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        r"^/api/[a-z0-9-]+/query/?$",
        r"^/api/translations/[^/]+/?$",
        r"^/api/parsers/dna-match/?$",
        r"^/api/trees/[^/]+/verify/?$",
        r"^/api/reports/[^/]+/file/?$",
        r"^/api/exporters/[^/]+/file/?$",
    )
)


def freeze_params(value: Any) -> Any:
    """Canonicalize query parameters so equivalent requests share an entry."""

    if isinstance(value, Mapping):
        return (
            "dict",
            tuple(
                sorted(
                    (str(key), freeze_params(item))
                    for key, item in value.items()
                )
            ),
        )
    if isinstance(value, (list, tuple)):
        return ("list", tuple(freeze_params(item) for item in value))
    if value is None or isinstance(value, (str, int, float, bool)):
        return (type(value).__name__, value)
    return (type(value).__name__, repr(value))


def _normalized_path(path: str) -> str:
    path = path.split("?", 1)[0]
    return path if path.startswith("/") else f"/{path}"


def cacheable_path(path: str) -> bool:
    """Return whether a path may be cached.

    Task and transaction endpoints are deliberately excluded: their responses
    describe mutable background/history state and must always be fresh.
    """

    normalized = _normalized_path(path)
    for prefix in ("/api/tasks", "/api/transactions"):
        if normalized == prefix or normalized.startswith(f"{prefix}/"):
            return False
    return True


def _safe_post(path: str) -> bool:
    normalized = _normalized_path(path)
    return any(pattern.match(normalized) for pattern in _SAFE_POST_PATTERNS)


_HEADER_NAMES = {
    "cache-control": "Cache-Control",
    "content-type": "Content-Type",
    "content-disposition": "Content-Disposition",
    "content-language": "Content-Language",
    "date": "Date",
    "etag": "ETag",
    "expires": "Expires",
    "last-modified": "Last-Modified",
    "vary": "Vary",
    "x-total-count": "X-Total-Count",
}


def _allowlisted_headers(response: httpx.Response) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key, value in response.headers.items():
        canonical = _HEADER_NAMES.get(key.lower())
        if canonical is not None:
            headers[canonical] = value
    return headers


def _has_no_store(response: httpx.Response) -> bool:
    cache_control = response.headers.get("Cache-Control", "")
    return "no-store" in cache_control.lower()


def _has_vary_star(response: httpx.Response) -> bool:
    vary = response.headers.get("Vary", "")
    return any(part.strip() == "*" for part in vary.split(","))


def _freshness_deadline(
    headers: Mapping[str, str], stored_at: float
) -> float | None:
    """Return an absolute monotonic freshness deadline, if constrained.

    ``no-cache``, ``max-age=0``, and an already-expired ``Expires`` value mean
    the entry may be stored but must be revalidated before every reuse.
    """

    cache_control = headers.get("Cache-Control", "")
    directives = [
        part.strip() for part in cache_control.split(",") if part.strip()
    ]
    parsed = [directive.partition("=") for directive in directives]
    # no-cache applies regardless of directive order; it must be checked before
    # honoring a max-age that would otherwise make the entry look fresh.
    if any(name.strip().lower() == "no-cache" for name, _, _ in parsed):
        return stored_at
    for name, _, value in parsed:
        if name.strip().lower() == "max-age":
            try:
                seconds = int(value.strip().strip('"'))
            except ValueError:
                return stored_at
            return stored_at + max(0, seconds)

    expires = headers.get("Expires")
    if expires:
        try:
            expires_at = parsedate_to_datetime(expires)
            if expires_at is None:
                return stored_at
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            remaining = expires_at.timestamp() - time.time()
        except (TypeError, ValueError, OverflowError):
            return stored_at
        return stored_at + max(0.0, remaining)
    return None


@dataclass(slots=True)
class CacheEntry:
    status: int
    headers: dict[str, str]
    body: bytes
    stored_at: float
    etag: str | None = None
    last_modified: str | None = None
    fresh_until: float | None = None

    def to_response(self) -> httpx.Response:
        return httpx.Response(
            self.status,
            headers=self.headers,
            content=self.body,
        )


@dataclass(slots=True)
class CacheLookup:
    entry: CacheEntry
    fresh: bool


class ResponseCache:
    """Bounded in-memory cache for successful GET responses."""

    def __init__(
        self,
        *,
        ttl: float,
        max_entries: int,
        max_entry_bytes: int,
        max_bytes: int,
        clock: Callable[[], float] | None = None,
        telemetry: Telemetry | None = None,
    ) -> None:
        self.ttl = ttl
        self.max_entries = max_entries
        self.max_entry_bytes = max_entry_bytes
        self.max_bytes = max_bytes
        self._clock = clock or time.monotonic
        self._telemetry: Telemetry = telemetry or NullTelemetry()
        self._entries: OrderedDict[tuple[Any, ...], CacheEntry] = OrderedDict()
        self._bytes = 0
        self._hits = 0
        self._misses = 0
        self._stale = 0
        self._revalidations = 0
        self._not_modified = 0
        self._stores = 0
        self._invalidations = 0
        self._evictions = 0
        self._inflight_shares = 0
        self._deduped_requests = 0

    @property
    def enabled(self) -> bool:
        return (
            self.ttl > 0
            and self.max_entries > 0
            and self.max_entry_bytes > 0
            and self.max_bytes > 0
        )

    def set_telemetry(self, telemetry: Telemetry) -> None:
        self._telemetry = telemetry

    def _event(self, event: str) -> None:
        try:
            self._telemetry.record_cache_event(event)
        except Exception:
            pass

    def _evict_locked(self) -> None:
        while self._entries and (
            len(self._entries) > self.max_entries
            or self._bytes > self.max_bytes
        ):
            _, entry = self._entries.popitem(last=False)
            self._bytes -= len(entry.body)
            self._evictions += 1
            self._event("evict")

    async def get(self, key: tuple[Any, ...]) -> CacheLookup | None:
        if not self.enabled:
            return None
        entry = self._entries.get(key)
        if entry is None:
            self._misses += 1
            self._event("miss")
            return None
        self._entries.move_to_end(key)
        freshness = self.ttl
        if entry.fresh_until is not None:
            freshness = min(
                freshness, max(0.0, entry.fresh_until - entry.stored_at)
            )
        if self._clock() - entry.stored_at < freshness:
            self._hits += 1
            self._event("hit")
            return CacheLookup(entry=entry, fresh=True)
        self._stale += 1
        self._event("stale")
        return CacheLookup(entry=entry, fresh=False)

    async def put(self, key: tuple[Any, ...], response: httpx.Response) -> bool:
        if not self.enabled or response.status_code != 200:
            return False
        if _has_no_store(response) or _has_vary_star(response):
            return False
        try:
            body = response.content
        except Exception:
            return False
        if len(body) > self.max_entry_bytes or len(body) > self.max_bytes:
            return False

        headers = _allowlisted_headers(response)
        stored_at = self._clock()
        entry = CacheEntry(
            status=response.status_code,
            headers=headers,
            body=body,
            stored_at=stored_at,
            etag=response.headers.get("ETag"),
            last_modified=response.headers.get("Last-Modified"),
            fresh_until=_freshness_deadline(headers, stored_at),
        )
        previous = self._entries.pop(key, None)
        if previous is not None:
            self._bytes -= len(previous.body)
        self._entries[key] = entry
        self._bytes += len(body)
        self._stores += 1
        self._event("store")
        self._evict_locked()
        return True

    async def refresh(
        self, key: tuple[Any, ...], response_304: httpx.Response
    ) -> httpx.Response | None:
        entry = self._entries.get(key)
        if not self.enabled or entry is None:
            return None
        if response_304.status_code != 304:
            return None
        if _has_no_store(response_304) or _has_vary_star(response_304):
            self._entries.pop(key, None)
            self._bytes -= len(entry.body)
            return None
        for header, value in _allowlisted_headers(response_304).items():
            entry.headers[header] = value
        entry.etag = entry.headers.get("ETag") or entry.etag
        entry.last_modified = (
            entry.headers.get("Last-Modified") or entry.last_modified
        )
        entry.stored_at = self._clock()
        entry.fresh_until = _freshness_deadline(
            entry.headers, entry.stored_at
        )
        self._entries.move_to_end(key)
        self._not_modified += 1
        self._event("not_modified")
        return entry.to_response()

    async def note_revalidation(self) -> None:
        if self.enabled:
            self._revalidations += 1

    async def note_inflight_share(self, count: int = 1) -> None:
        """Record callers that joined an existing in-flight GET."""

        if count > 0:
            self._inflight_shares += count

    async def note_deduped_requests(self, count: int) -> None:
        """Record batch requests collapsed by request deduplication."""

        if count > 0:
            self._deduped_requests += count

    async def invalidate_for_write(self, method: str, path: str) -> None:
        if not self.enabled:
            return
        method = method.upper()
        if method == "GET":
            return
        if method == "POST" and _safe_post(path):
            return
        if self._entries:
            self._entries.clear()
            self._bytes = 0
        self._invalidations += 1
        self._event("invalidate")

    async def clear(self) -> None:
        self._entries.clear()
        self._bytes = 0

    async def stats(self) -> dict[str, Any]:
        lookups = self._hits + self._misses
        return {
            "enabled": self.enabled,
            "ttl": self.ttl,
            "entries": len(self._entries),
            "bytes": self._bytes,
            "hits": self._hits,
            "misses": self._misses,
            "stale": self._stale,
            "revalidations": self._revalidations,
            "not_modified": self._not_modified,
            "stores": self._stores,
            "invalidations": self._invalidations,
            "evictions": self._evictions,
            "hit_ratio": self._hits / lookups if lookups else 0.0,
            "inflight_shares": self._inflight_shares,
            "deduped_requests": self._deduped_requests,
        }
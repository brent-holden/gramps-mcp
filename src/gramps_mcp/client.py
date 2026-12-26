from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial, wraps
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import __version__
from .cache import CacheEntry, ResponseCache, cacheable_path, freeze_params
from .config import Settings, account_identity
from .telemetry import NullTelemetry, OTelTelemetry, Telemetry


@dataclass(frozen=True, slots=True)
class BatchResult:
    """One item from a batch read, preserving its request path."""

    path: str
    ok: bool
    data: Any = None
    error: str | None = None
    status_code: int | None = None


class GrampsApiError(RuntimeError):
    """An actionable error returned by Gramps Web."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


@dataclass
class _OperationMemo:
    """Context-local GET memo shared by one tool operation."""

    depth: int = 0
    closed: bool = False
    entries: dict[tuple[Any, ...], CacheEntry] = field(default_factory=dict)


_OPERATION_MEMO: ContextVar[_OperationMemo | None] = ContextVar(
    "gramps_mcp_operation_memo", default=None
)


@contextmanager
def operation_scope() -> Iterator[None]:
    """Open an operation-scoped GET memo for the current context.

    ``tool_errors`` delimits tool calls with ``telemetry.tool_span``; the
    client wraps that span so every tool call gets a fresh memo while the
    response cache is enabled. Nested scopes (a tool calling another tool)
    share the outer memo and only the outermost exit clears it.
    """

    state = _OPERATION_MEMO.get()
    if state is None or state.closed:
        state = _OperationMemo(depth=1)
        token = _OPERATION_MEMO.set(state)
        try:
            yield
        finally:
            state.entries.clear()
            state.closed = True
            _OPERATION_MEMO.reset(token)
        return
    state.depth += 1
    try:
        yield
    finally:
        state.depth -= 1
        if state.depth <= 0:
            state.entries.clear()
            state.closed = True


def _current_operation_entries() -> dict[tuple[Any, ...], CacheEntry] | None:
    state = _OPERATION_MEMO.get()
    if state is None or state.closed:
        return None
    return state.entries


def _clear_operation_memo() -> None:
    state = _OPERATION_MEMO.get()
    if state is not None:
        state.entries.clear()


def _decoded_response_headers(response: httpx.Response) -> dict[str, str]:
    """Return headers for an already-decoded response body.

    ``httpx.Response.content`` is decompressed, so replaying the original
    ``Content-Encoding``/``Content-Length`` headers would make httpx try to
    decompress the body a second time.
    """

    return {
        key: value
        for key, value in response.headers.items()
        if key.lower()
        not in {"content-encoding", "content-length", "transfer-encoding"}
    }


def _install_operation_scope_hook(telemetry: Any) -> None:
    """Wrap one telemetry instance's ``tool_span`` with an operation scope."""

    original = getattr(telemetry, "tool_span", None)
    if original is None or getattr(original, "_gramps_operation_scope", False):
        return

    @contextmanager
    @wraps(original)
    def tool_span(name: str) -> Iterator[Any]:
        with operation_scope():
            with original(name) as span:
                yield span

    setattr(tool_span, "_gramps_operation_scope", True)
    try:
        telemetry.tool_span = tool_span
    except Exception:
        pass


def _install_class_operation_scope_hook(cls: type) -> None:
    """Wrap a telemetry class's ``tool_span`` (default/fallback telemetry)."""

    original = cls.__dict__.get("tool_span")
    if original is None or getattr(original, "_gramps_operation_scope", False):
        return

    @contextmanager
    @wraps(original)
    def tool_span(self: Any, name: str) -> Iterator[Any]:
        with operation_scope():
            with original(self, name) as span:
                yield span

    setattr(tool_span, "_gramps_operation_scope", True)
    cls.tool_span = tool_span  # type: ignore[attr-defined]


def _install_tool_telemetry_hook() -> None:
    """Make ``tool_errors`` open an operation scope for any telemetry object.

    ``tool_errors`` resolves telemetry through ``shared._tool_telemetry`` at
    call time. Wrapping that resolver here keeps the integration in the
    client module while covering custom telemetry implementations too.
    """

    try:
        from . import shared
    except Exception:
        return
    original = getattr(shared, "_tool_telemetry", None)
    if original is None or getattr(original, "_gramps_operation_scope", False):
        return

    @wraps(original)
    def _tool_telemetry(args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        telemetry = original(args, kwargs)
        _install_operation_scope_hook(telemetry)
        return telemetry

    setattr(_tool_telemetry, "_gramps_operation_scope", True)
    try:
        shared._tool_telemetry = _tool_telemetry
    except Exception:
        pass


# ``tool_errors`` falls back to a fresh NullTelemetry when the lifespan has
# none, so the default implementation must open operation scopes too.
_install_class_operation_scope_hook(NullTelemetry)
_install_class_operation_scope_hook(OTelTelemetry)


async def iter_list_pages(
    client: Any,
    path: str,
    *,
    params: Mapping[str, Any] | None = None,
    page_size: int = 100,
    use_cache: bool = True,
    readahead: int | None = None,
    start_page: int = 1,
) -> AsyncIterator[dict[str, Any]]:
    """Yield list pages in order, using ``X-Total-Count`` to stop exactly.

    Page 1 is fetched first. When the server reports a total, the remaining
    page numbers are derived from it and fetched with bounded readahead, so
    an exact-multiple total never causes an empty trailing request. Without
    a total, the helper falls back to short-page termination.
    """

    if page_size < 1:
        raise ValueError("page_size must be >= 1")
    if start_page < 1:
        raise ValueError("start_page must be >= 1")
    base_params = dict(params or {})
    base_params.pop("page", None)
    base_params["pagesize"] = page_size

    async def fetch(page: int) -> dict[str, Any]:
        page_params = dict(base_params)
        page_params["page"] = page
        payload = await client.get_list(
            path, params=page_params, use_cache=use_cache
        )
        if isinstance(payload, list):
            return {"items": payload, "total": None}
        if not isinstance(payload, dict):
            return {"items": [], "total": None}
        return payload

    def page_items(payload: dict[str, Any]) -> list[Any]:
        items = payload.get("items")
        return items if isinstance(items, list) else []

    first = await fetch(start_page)
    yield first
    first_count = len(page_items(first))
    total = first.get("total")
    if not isinstance(total, int) or isinstance(total, bool) or total < 0:
        # Without a total, a short page is the only end signal. Use the first
        # page's actual size so a server-side page-size cap does not truncate
        # the scan.
        effective_size = first_count if first_count > 0 else page_size
        page = start_page
        while first_count >= effective_size:
            page += 1
            payload = await fetch(page)
            yield payload
            first_count = len(page_items(payload))
            if first_count < effective_size:
                break
        return

    # A server may cap pages below the requested size. Infer the effective
    # size from a short first page when the total proves more rows remain.
    effective_size = page_size
    if (
        start_page == 1
        and 0 < first_count < page_size
        and total > first_count
    ):
        effective_size = first_count
    last_page = max(
        start_page, (total + effective_size - 1) // effective_size
    )
    if start_page >= last_page:
        return

    if readahead is None:
        settings = getattr(client, "settings", None)
        readahead = getattr(settings, "max_concurrency", 4)
    limit = max(1, min(int(readahead), 32))
    pending: dict[int, asyncio.Task[dict[str, Any]]] = {}
    next_page = start_page + 1
    try:
        while next_page <= last_page or pending:
            while next_page <= last_page and len(pending) < limit:
                pending[next_page] = asyncio.create_task(fetch(next_page))
                next_page += 1
            page = min(pending)
            yield await pending.pop(page)
    finally:
        for task in pending.values():
            task.cancel()
        if pending:
            await asyncio.gather(*pending.values(), return_exceptions=True)


class GrampsClient:
    """Small async client for the Gramps Web REST API.

    Authentication uses a bearer token when supplied, otherwise a refresh
    token, otherwise username/password. Tokens are refreshed once on a 401.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        token_sink: Any = None,
    ):
        self.settings = settings
        self._token_sink = token_sink
        self._credential_unhealthy = False
        self._client = httpx.AsyncClient(
            timeout=settings.timeout,
            transport=transport,
            headers={
                "Accept": "application/json",
                "User-Agent": f"gramps-mcp/{__version__}",
            },
        )
        self._access_token = settings.access_token
        self._refresh_token = settings.refresh_token
        self._cache_identity_fields_snapshot = self._cache_identity_fields()
        self._cache_identity_hash = self._compute_cache_identity()
        self._token_lock = asyncio.Lock()
        self._rate_lock = asyncio.Lock()
        self._last_request = 0.0
        self._min_interval = 0.05
        self._cache = ResponseCache(
            ttl=settings.cache_ttl,
            max_entries=settings.cache_max_entries,
            max_entry_bytes=settings.cache_max_entry_bytes,
            max_bytes=settings.cache_max_bytes,
        )
        self._inflight: dict[tuple[Any, ...], asyncio.Task[httpx.Response]] = {}
        self.telemetry: Telemetry = NullTelemetry()
        self._server_address = urlsplit(settings.api_url).hostname or ""
        _install_tool_telemetry_hook()

    async def aclose(self) -> None:
        await self._client.aclose()

    def set_telemetry(self, telemetry: Telemetry) -> None:
        self.telemetry = telemetry
        self._cache.set_telemetry(telemetry)
        _install_operation_scope_hook(telemetry)

    @contextmanager
    def operation_scope(self) -> Iterator[None]:
        """Open an operation-scoped GET memo for a sequence of reads."""

        with operation_scope():
            yield

    def iter_list_pages(
        self,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        page_size: int = 100,
        use_cache: bool = True,
        readahead: int | None = None,
        start_page: int = 1,
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield list pages in order with exact ``X-Total-Count`` bounds."""

        return iter_list_pages(
            self,
            path,
            params=params,
            page_size=page_size,
            use_cache=use_cache,
            readahead=readahead,
            start_page=start_page,
        )

    async def cache_stats(self) -> dict[str, Any]:
        return await self._cache.stats()

    async def cache_clear(self) -> None:
        _clear_operation_memo()
        await self._cache.clear()

    def _cache_identity_fields(self) -> tuple[str, ...]:
        """Return the cheap-to-compare material for the identity hash."""

        return (
            self.settings.api_url,
            self.settings.username or "",
            self.settings.access_token or "",
            self.settings.refresh_token or "",
            self.settings.semantic_tree_id or "",
            self._access_token or "",
        )

    def _compute_cache_identity(self) -> str:
        """Hash the effective API account/tree identity for cache isolation."""

        material = "\n".join(
            (
                self.settings.api_url,
                account_identity(
                    self.settings.username,
                    self.settings.access_token,
                    self.settings.refresh_token,
                ),
                self.settings.semantic_tree_id or "",
                self._access_token or "",
            )
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]

    def _refresh_cache_identity(self) -> None:
        """Recompute the cached identity hash only when its inputs change."""

        fields = self._cache_identity_fields()
        if fields != self._cache_identity_fields_snapshot:
            self._cache_identity_fields_snapshot = fields
            self._cache_identity_hash = self._compute_cache_identity()

    def _cache_key(
        self, path: str, params: dict[str, Any] | None
    ) -> tuple[Any, ...]:
        self._refresh_cache_identity()
        return (
            self.settings.api_url,
            self._cache_identity_hash,
            "GET",
            path,
            freeze_params(params or {}),
        )

    async def _set_access_token(self, token: str | None) -> None:
        if token == self._access_token:
            return
        self._access_token = token
        self._cache_identity_fields_snapshot = self._cache_identity_fields()
        self._cache_identity_hash = self._compute_cache_identity()
        _clear_operation_memo()
        await self._cache.clear()

    def _url(self, path: str) -> str:
        return f"{self.settings.api_url}/{path.lstrip('/')}"

    @staticmethod
    def _retry_delay(response: httpx.Response, attempt: int) -> float:
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                return min(max(float(retry_after), 0.1), 10.0)
            except ValueError:
                pass
        return min(1.0 * (2**attempt), 5.0)

    async def _post_auth(self, path: str, **kwargs: Any) -> httpx.Response:
        """POST to an auth endpoint, backing off on its 1/second limit."""
        response = None
        for attempt in range(4):
            response = await self._send("POST", path, **kwargs)
            if response.status_code != 429:
                return response
            await asyncio.sleep(self._retry_delay(response, attempt))
        assert response is not None
        return response

    async def _throttle(self) -> None:
        async with self._rate_lock:
            wait = self._min_interval - (time.monotonic() - self._last_request)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_request = time.monotonic()

    @staticmethod
    def _response_message(response: httpx.Response) -> str:
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            for key in ("message", "error", "detail"):
                value = payload.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        text = response.text.strip()
        return text[:300]

    @classmethod
    def _error_from_response(cls, response: httpx.Response) -> GrampsApiError:
        detail = cls._response_message(response)
        prefixes = {
            400: "Bad request",
            401: "Authentication failed or expired",
            403: "Permission denied",
            404: "Not found",
            405: "Operation not allowed",
            409: "Conflict",
            412: "Resource changed since it was read",
            422: "Invalid request",
            429: "Rate limited by Gramps Web",
        }
        prefix = prefixes.get(response.status_code, f"Gramps API error {response.status_code}")
        message = f"{prefix}: {detail}" if detail else prefix
        return GrampsApiError(message, response.status_code)

    async def _persist_token_update(
        self,
        access_token: str | None,
        refresh_token: str | None,
    ) -> None:
        """Persist rotated token material or fail closed.

        A write-back failure marks this client unhealthy so a stale in-memory
        token is never reused after the encrypted record could not be updated.
        """

        if self._token_sink is None:
            return
        from .identity import CredentialWriteBackError, TokenUpdate

        try:
            await self._token_sink(
                TokenUpdate(
                    access_token=access_token,
                    refresh_token=refresh_token,
                )
            )
        except CredentialWriteBackError:
            self._credential_unhealthy = True
            raise
        except Exception as exc:
            self._credential_unhealthy = True
            raise CredentialWriteBackError(
                "credential write-back failed"
            ) from exc

    async def _token(self) -> str:
        if self._credential_unhealthy:
            from .identity import CredentialWriteBackError

            raise CredentialWriteBackError(
                "credential write-back failed; re-register credentials"
            )
        if self._access_token:
            return self._access_token
        async with self._token_lock:
            if self._credential_unhealthy:
                from .identity import CredentialWriteBackError

                raise CredentialWriteBackError(
                    "credential write-back failed; re-register credentials"
                )
            if self._access_token:
                return self._access_token

            if self._refresh_token:
                response = await self._post_auth(
                    "/api/token/refresh/",
                    headers={"Authorization": f"Bearer {self._refresh_token}"},
                )
                if response.status_code == 200:
                    payload = response.json()
                    token = payload["access_token"]
                    rotated = payload.get("refresh_token")
                    if isinstance(rotated, str) and rotated:
                        self._refresh_token = rotated
                    await self._persist_token_update(
                        token, self._refresh_token
                    )
                    await self._set_access_token(token)
                    return token
                self._refresh_token = None
                await self._set_access_token(None)

            if self.settings.username and self.settings.password:
                response = await self._post_auth(
                    "/api/token/",
                    json={
                        "username": self.settings.username,
                        "password": self.settings.password,
                    },
                )
                if response.status_code != 200:
                    raise self._error_from_response(response)
                payload = response.json()
                self._refresh_token = payload.get("refresh_token")
                token = payload["access_token"]
                await self._persist_token_update(
                    token, self._refresh_token
                )
                await self._set_access_token(token)
                return token

            raise GrampsApiError(
                "No valid Gramps credentials. Set GRAMPS_USERNAME and "
                "GRAMPS_PASSWORD, or GRAMPS_ACCESS_TOKEN."
            )

    async def _send(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Send one HTTP request with telemetry; never attach payloads."""

        started = time.monotonic()
        status_code: int | None = None
        error_type: str | None = None
        with self.telemetry.http_span(
            method,
            path.split("?", 1)[0],
            self._server_address,
            self.settings.profile_name,
        ) as span:
            try:
                response = await self._client.request(
                    method,
                    self._url(path),
                    params=params,
                    json=json,
                    content=content,
                    headers=headers,
                )
                status_code = response.status_code
                self.telemetry.set_attribute(
                    span, "http.response.status_code", status_code
                )
                return response
            except Exception as exc:
                error_type = type(exc).__name__
                raise
            finally:
                self.telemetry.record_http_request(
                    method,
                    status_code,
                    time.monotonic() - started,
                    error_type,
                )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        content: bytes | None = None,
        extra_headers: dict[str, str] | None = None,
        retry_on_401: bool = True,
        retry_on_429: int = 3,
    ) -> httpx.Response:
        await self._throttle()
        token = await self._token()
        headers = {"Authorization": f"Bearer {token}"}
        if extra_headers:
            headers.update(extra_headers)
        response = await self._send(
            method,
            path,
            params=params,
            json=json,
            content=content,
            headers=headers,
        )
        if response.status_code == 401 and retry_on_401:
            # A 401 means the request was not authenticated, so it is safe to
            # refresh the token and replay it, including for writes.
            await self._set_access_token(None)
            return await self._request(
                method,
                path,
                params=params,
                json=json,
                content=content,
                extra_headers=extra_headers,
                retry_on_401=False,
                retry_on_429=retry_on_429,
            )
        if response.status_code == 429 and retry_on_429 > 0 and method.upper() == "GET":
            await asyncio.sleep(self._retry_delay(response, 3 - retry_on_429))
            return await self._request(
                method,
                path,
                params=params,
                json=json,
                content=content,
                extra_headers=extra_headers,
                retry_on_401=retry_on_401,
                retry_on_429=retry_on_429 - 1,
            )
        if response.status_code >= 400:
            raise self._error_from_response(response)
        if method.upper() != "GET":
            _clear_operation_memo()
            await self._cache.invalidate_for_write(method, path)
        return response

    async def _get_cached(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        use_cache: bool = True,
    ) -> httpx.Response:
        if not use_cache or not self._cache.enabled or not cacheable_path(path):
            # Strict reads bypass the response cache, single-flight, and the
            # operation memo. A disabled cache also disables the memo so
            # structural re-scans still reach the server.
            return await self._request("GET", path, params=params)

        memo = _current_operation_entries()

        # Establish the effective identity before reading or writing the cache
        # or memo so one account/tree can never observe another's entries.
        await self._token()
        key = self._cache_key(path, params)

        if memo is not None:
            entry = memo.get(key)
            if entry is not None:
                return entry.to_response()

        # Join an in-flight fetch before touching the cache so shared callers
        # do not inflate miss counters or repeat the lookup.
        task = self._inflight.get(key)
        if task is not None:
            await self._cache.note_inflight_share()
            response = await asyncio.shield(task)
            if memo is not None:
                self._memo_store(memo, key, response)
            return self._clone_response(response)

        lookup = await self._cache.get(key)
        if lookup is not None and lookup.fresh:
            response = lookup.entry.to_response()
            if memo is not None:
                self._memo_store(memo, key, response)
            return response

        task = self._inflight.get(key)
        if task is None:
            task = asyncio.create_task(
                self._fetch_for_cache(path, params, key, lookup)
            )
            self._inflight[key] = task
            task.add_done_callback(partial(self._inflight_done, key))
        else:
            await self._cache.note_inflight_share()
        response = await asyncio.shield(task)
        if memo is not None:
            self._memo_store(memo, key, response)
        return self._clone_response(response)

    @staticmethod
    def _clone_response(response: httpx.Response) -> httpx.Response:
        """Return an independent response for one single-flight caller."""

        return httpx.Response(
            response.status_code,
            headers=_decoded_response_headers(response),
            content=response.content,
        )

    @staticmethod
    def _memo_store(
        memo: dict[tuple[Any, ...], CacheEntry],
        key: tuple[Any, ...],
        response: httpx.Response,
    ) -> None:
        if response.status_code != 200:
            return
        try:
            body = response.content
        except Exception:
            return
        memo[key] = CacheEntry(
            status=response.status_code,
            headers=_decoded_response_headers(response),
            body=body,
            stored_at=0.0,
        )

    def _inflight_done(
        self, key: tuple[Any, ...], task: asyncio.Task[httpx.Response]
    ) -> None:
        self._inflight.pop(key, None)
        if not task.cancelled():
            # Retrieve the exception so a failed shared fetch does not log
            # "exception was never retrieved" when all callers were cancelled.
            try:
                task.exception()
            except BaseException:
                pass

    async def _fetch_for_cache(
        self,
        path: str,
        params: dict[str, Any] | None,
        key: tuple[Any, ...],
        lookup: Any,
    ) -> httpx.Response:
        """Fetch or revalidate one cache key for the single-flight leader."""

        if lookup is not None:
            entry = lookup.entry
            if entry.etag or entry.last_modified:
                validators: dict[str, str] = {}
                if entry.etag:
                    validators["If-None-Match"] = entry.etag
                if entry.last_modified:
                    validators["If-Modified-Since"] = entry.last_modified
                await self._cache.note_revalidation()
                response = await self._request(
                    "GET",
                    path,
                    params=params,
                    extra_headers=validators,
                )
                if response.status_code == 304:
                    refreshed = await self._cache.refresh(key, response)
                    if refreshed is not None:
                        return refreshed
                else:
                    if response.status_code == 200:
                        await self._cache.put(key, response)
                    return response

        response = await self._request("GET", path, params=params)
        if response.status_code == 200:
            await self._cache.put(key, response)
        return response

    @staticmethod
    def _decode(response: httpx.Response) -> Any:
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError:
            return {"content": response.text}

    async def get_json(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        use_cache: bool = True,
    ) -> Any:
        response = await self._get_cached(path, params=params, use_cache=use_cache)
        return self._decode(response)

    async def get_response(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        use_cache: bool = True,
    ) -> httpx.Response:
        """Return the raw response, for report and file downloads."""

        return await self._get_cached(path, params=params, use_cache=use_cache)

    async def post_json(
        self,
        path: str,
        *,
        json: Any = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        response = await self._request("POST", path, json=json, params=params)
        return self._decode(response)

    async def put_json(
        self,
        path: str,
        *,
        json: Any,
        extra_headers: dict[str, str] | None = None,
    ) -> Any:
        response = await self._request(
            "PUT", path, json=json, extra_headers=extra_headers
        )
        return self._decode(response)

    async def delete_json(
        self, path: str, *, params: dict[str, Any] | None = None
    ) -> Any:
        response = await self._request("DELETE", path, params=params)
        return self._decode(response)

    async def post_content(
        self,
        path: str,
        *,
        content: bytes,
        content_type: str,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """POST raw bytes, used for media and file uploads."""

        response = await self._request(
            "POST",
            path,
            content=content,
            params=params,
            extra_headers={"Content-Type": content_type},
        )
        return self._decode(response)

    async def put_content(
        self,
        path: str,
        *,
        content: bytes,
        content_type: str,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """PUT raw bytes, used to replace a media file."""

        response = await self._request(
            "PUT",
            path,
            content=content,
            params=params,
            extra_headers={"Content-Type": content_type},
        )
        return self._decode(response)

    async def get_list(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        response = await self._get_cached(path, params=params, use_cache=use_cache)
        payload = self._decode(response)
        if isinstance(payload, list):
            items = payload
        elif isinstance(payload, dict) and isinstance(payload.get("items"), list):
            items = payload["items"]
        else:
            items = payload
        total_header = response.headers.get("X-Total-Count")
        total = int(total_header) if total_header and total_header.isdigit() else None
        return {"items": items, "total": total}

    async def get_many_json(
        self,
        requests: Sequence[tuple[str, dict[str, Any] | None]],
        *,
        max_concurrency: int | None = None,
        use_cache: bool = True,
    ) -> list[BatchResult]:
        """Fetch many GETs concurrently, preserving input order.

        Duplicate ``(path, params)`` requests are fetched once and expanded
        back into their input positions. Individual failures are captured in
        their BatchResult so one missing handle does not fail the whole batch.
        """

        limit = (
            self.settings.max_concurrency
            if max_concurrency is None
            else max_concurrency
        )
        limit = max(1, min(int(limit), 32))
        semaphore = asyncio.Semaphore(limit)

        keys: list[tuple[Any, ...]] = []
        unique_requests: dict[
            tuple[Any, ...], tuple[str, dict[str, Any] | None]
        ] = {}
        for path, params in requests:
            key = (path, freeze_params(params or {}))
            keys.append(key)
            unique_requests.setdefault(key, (path, params))
        unique_keys = list(unique_requests)
        await self._cache.note_deduped_requests(len(keys) - len(unique_keys))

        async def fetch(path: str, params: dict[str, Any] | None) -> BatchResult:
            async with semaphore:
                try:
                    data = await self.get_json(
                        path, params=params, use_cache=use_cache
                    )
                    return BatchResult(path=path, ok=True, data=data)
                except GrampsApiError as exc:
                    return BatchResult(
                        path=path,
                        ok=False,
                        error=str(exc),
                        status_code=exc.status_code,
                    )
                except (httpx.HTTPError, OSError) as exc:
                    return BatchResult(
                        path=path,
                        ok=False,
                        error=f"Could not reach Gramps Web: {exc}",
                    )
                except Exception as exc:
                    return BatchResult(
                        path=path,
                        ok=False,
                        error=f"{type(exc).__name__}: {exc}",
                    )

        unique_results = await asyncio.gather(
            *(fetch(*unique_requests[key]) for key in unique_keys)
        )
        by_key = dict(zip(unique_keys, unique_results))
        return [by_key[key] for key in keys]
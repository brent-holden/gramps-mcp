from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import __version__
from .cache import ResponseCache, cacheable_path, freeze_params
from .config import Settings, account_identity
from .telemetry import NullTelemetry, Telemetry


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
    ):
        self.settings = settings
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
        self.telemetry: Telemetry = NullTelemetry()
        self._server_address = urlsplit(settings.api_url).hostname or ""

    async def aclose(self) -> None:
        await self._client.aclose()

    def set_telemetry(self, telemetry: Telemetry) -> None:
        self.telemetry = telemetry
        self._cache.set_telemetry(telemetry)

    async def cache_stats(self) -> dict[str, Any]:
        return await self._cache.stats()

    async def cache_clear(self) -> None:
        await self._cache.clear()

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

    def _cache_key(
        self, path: str, params: dict[str, Any] | None
    ) -> tuple[Any, ...]:
        return (
            self.settings.api_url,
            self._compute_cache_identity(),
            "GET",
            path,
            freeze_params(params or {}),
        )

    async def _set_access_token(self, token: str | None) -> None:
        if token == self._access_token:
            return
        self._access_token = token
        self._cache_identity_hash = self._compute_cache_identity()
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

    async def _token(self) -> str:
        if self._access_token:
            return self._access_token
        async with self._token_lock:
            if self._access_token:
                return self._access_token

            if self._refresh_token:
                response = await self._post_auth(
                    "/api/token/refresh/",
                    headers={"Authorization": f"Bearer {self._refresh_token}"},
                )
                if response.status_code == 200:
                    token = response.json()["access_token"]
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
            return await self._request("GET", path, params=params)

        # Establish the effective identity before reading or writing the cache
        # so one account/tree can never observe another's entries.
        await self._token()
        key = self._cache_key(path, params)
        lookup = await self._cache.get(key)
        if lookup is not None and lookup.fresh:
            return lookup.entry.to_response()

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
                        await self._cache.put(
                            self._cache_key(path, params), response
                        )
                    return response

        response = await self._request("GET", path, params=params)
        if response.status_code == 200:
            await self._cache.put(self._cache_key(path, params), response)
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
    ) -> list[BatchResult]:
        """Fetch many GETs concurrently, preserving input order.

        Individual failures are captured in their BatchResult so one missing
        handle does not fail the whole batch.
        """

        limit = (
            self.settings.max_concurrency
            if max_concurrency is None
            else max_concurrency
        )
        limit = max(1, min(int(limit), 32))
        semaphore = asyncio.Semaphore(limit)

        async def fetch(path: str, params: dict[str, Any] | None) -> BatchResult:
            async with semaphore:
                try:
                    data = await self.get_json(path, params=params)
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

        return list(
            await asyncio.gather(
                *(fetch(path, params) for path, params in requests)
            )
        )
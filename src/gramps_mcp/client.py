from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from . import __version__
from .config import Settings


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
        self._token_lock = asyncio.Lock()
        self._rate_lock = asyncio.Lock()
        self._last_request = 0.0
        self._min_interval = 0.05

    async def aclose(self) -> None:
        await self._client.aclose()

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
            response = await self._client.post(self._url(path), **kwargs)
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
                    self._access_token = response.json()["access_token"]
                    return self._access_token
                self._refresh_token = None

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
                self._access_token = payload["access_token"]
                self._refresh_token = payload.get("refresh_token")
                return self._access_token

            raise GrampsApiError(
                "No valid Gramps credentials. Set GRAMPS_USERNAME and "
                "GRAMPS_PASSWORD, or GRAMPS_ACCESS_TOKEN."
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
        response = await self._client.request(
            method,
            self._url(path),
            params=params,
            json=json,
            content=content,
            headers=headers,
        )
        if response.status_code == 401 and retry_on_401:
            # A 401 means the request was not authenticated, so it is safe to
            # refresh the token and replay it, including for writes.
            self._access_token = None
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
        self, path: str, *, params: dict[str, Any] | None = None
    ) -> Any:
        response = await self._request("GET", path, params=params)
        return self._decode(response)

    async def get_response(
        self, path: str, *, params: dict[str, Any] | None = None
    ) -> httpx.Response:
        """Return the raw response, for report and file downloads."""

        return await self._request("GET", path, params=params)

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
        self, path: str, *, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        response = await self._request("GET", path, params=params)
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
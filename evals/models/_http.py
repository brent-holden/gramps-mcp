"""Shared HTTP retry helper for live provider adapters."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from ..config import ProviderError


async def post_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str],
    payload: dict[str, Any],
    max_retries: int,
) -> dict[str, Any]:
    """POST JSON with bounded retries for 429/5xx responses.

    Validation/context-length errors are not retried.  Error messages never
    include request headers, so API keys cannot leak through exceptions.
    """

    attempt = 0
    while True:
        try:
            response = await client.post(url, headers=headers, json=payload)
        except (httpx.HTTPError, OSError) as exc:
            if attempt >= max_retries:
                raise ProviderError(
                    f"Provider request failed: {type(exc).__name__}: {exc}"
                ) from exc
            await asyncio.sleep(min(2**attempt, 8))
            attempt += 1
            continue
        if response.status_code < 400:
            try:
                data = response.json()
            except ValueError as exc:
                raise ProviderError("Provider returned invalid JSON") from exc
            if not isinstance(data, dict):
                raise ProviderError("Provider returned an unexpected payload")
            return data
        retryable = response.status_code == 429 or response.status_code >= 500
        if not retryable or attempt >= max_retries:
            detail = _safe_error_detail(response)
            raise ProviderError(
                f"Provider HTTP {response.status_code}: {detail}"
            )
        retry_after = response.headers.get("Retry-After")
        delay = None
        if retry_after:
            try:
                delay = min(max(float(retry_after), 0.1), 30.0)
            except ValueError:
                delay = None
        if delay is None:
            delay = min(2**attempt, 8)
        await asyncio.sleep(delay)
        attempt += 1


def _safe_error_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            message = error.get("message")
            if isinstance(message, str):
                return message[:500]
        for key in ("message", "detail", "error"):
            value = payload.get(key)
            if isinstance(value, str):
                return value[:500]
    return response.text[:500]


def json_arguments(raw: str | None) -> tuple[dict[str, Any], str | None]:
    """Parse tool-call arguments, returning ``(args, error)``."""

    if raw is None or not raw.strip():
        return {}, None
    try:
        value = json.loads(raw)
    except ValueError as exc:
        return {}, f"Malformed tool arguments: {exc}"
    if not isinstance(value, dict):
        return {}, "Tool arguments must be a JSON object"
    return value, None
from __future__ import annotations

import httpx
import pytest

from gramps_mcp.client import GrampsApiError, GrampsClient
from gramps_mcp.config import Settings


def make_settings() -> Settings:
    return Settings(
        api_url="http://gramps.test",
        username="tester",
        password="secret",
    )


@pytest.mark.anyio
async def test_token_login_and_pagination():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/token/":
            return httpx.Response(
                200, json={"access_token": "access", "refresh_token": "refresh"}
            )
        if request.url.path == "/api/people/":
            assert request.headers["Authorization"] == "Bearer access"
            return httpx.Response(
                200,
                json=[{"handle": "abc"}],
                headers={"X-Total-Count": "1"},
            )
        return httpx.Response(404, json={"message": "missing"})

    client = GrampsClient(make_settings(), transport=httpx.MockTransport(handler))
    try:
        payload = await client.get_list("/api/people/", params={"pagesize": 1})
    finally:
        await client.aclose()

    assert payload == {"items": [{"handle": "abc"}], "total": 1}


@pytest.mark.anyio
async def test_401_refreshes_access_token():
    calls = {"people": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/token/":
            return httpx.Response(
                200, json={"access_token": "expired", "refresh_token": "refresh"}
            )
        if request.url.path == "/api/token/refresh/":
            assert request.headers["Authorization"] == "Bearer refresh"
            return httpx.Response(200, json={"access_token": "fresh"})
        if request.url.path == "/api/people/":
            calls["people"] += 1
            if calls["people"] == 1:
                assert request.headers["Authorization"] == "Bearer expired"
                return httpx.Response(401, json={"message": "expired"})
            assert request.headers["Authorization"] == "Bearer fresh"
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={"message": "missing"})

    client = GrampsClient(make_settings(), transport=httpx.MockTransport(handler))
    try:
        payload = await client.get_list("/api/people/")
    finally:
        await client.aclose()

    assert payload["items"] == []
    assert calls["people"] == 2


@pytest.mark.anyio
async def test_429_is_retried_for_reads():
    calls = {"people": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/token/":
            return httpx.Response(
                200, json={"access_token": "access", "refresh_token": "refresh"}
            )
        if request.url.path == "/api/people/":
            calls["people"] += 1
            if calls["people"] == 1:
                return httpx.Response(
                    429,
                    json={"message": "slow down"},
                    headers={"Retry-After": "0"},
                )
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={"message": "missing"})

    client = GrampsClient(make_settings(), transport=httpx.MockTransport(handler))
    try:
        payload = await client.get_list("/api/people/")
    finally:
        await client.aclose()

    assert payload["items"] == []
    assert calls["people"] == 2


@pytest.mark.anyio
async def test_api_error_is_actionable():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/token/":
            return httpx.Response(
                200, json={"access_token": "access", "refresh_token": "refresh"}
            )
        return httpx.Response(404, json={"message": "Person not found"})

    client = GrampsClient(make_settings(), transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(GrampsApiError, match="Not found: Person not found"):
            await client.get_json("/api/people/nope")
    finally:
        await client.aclose()
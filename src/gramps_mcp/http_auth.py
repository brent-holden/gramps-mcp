from __future__ import annotations

import asyncio
import hashlib
import secrets
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from pydantic import AnyHttpUrl

from .config import HttpAuthConfig

_MISSING = object()


def _normalize_resource_url(value: str) -> str:
    """Normalize URL variants for audience comparison."""

    cleaned = value.strip()
    try:
        parsed = urlsplit(cleaned)
        if not parsed.scheme or not parsed.netloc:
            return cleaned.rstrip("/")
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = parsed.port
    except ValueError:
        return cleaned.rstrip("/")
    default_port = (scheme == "https" and port == 443) or (
        scheme == "http" and port == 80
    )
    netloc = host
    if port is not None and not default_port:
        netloc = f"{netloc}:{port}"
    return urlunsplit(
        (
            scheme,
            netloc,
            parsed.path.rstrip("/"),
            "",
            "",
        )
    )


class StaticTokenVerifier(TokenVerifier):
    """Validate a single static bearer token for HTTP transport."""

    def __init__(
        self,
        expected_token: str,
        scopes: list[str] | tuple[str, ...] | None = None,
        client_id: str = "gramps-mcp",
        resource: str | None = None,
    ):
        self._expected = expected_token
        self._scopes = list(scopes) if scopes is not None else ["gramps"]
        self._client_id = client_id
        self._resource = resource

    async def verify_token(self, token: str) -> AccessToken | None:
        if not token:
            return None
        try:
            valid = secrets.compare_digest(
                token.encode("utf-8"), self._expected.encode("utf-8")
            )
        except Exception:
            return None
        if not valid:
            return None
        return AccessToken(
            token=token,
            client_id=self._client_id,
            scopes=list(self._scopes),
            resource=self._resource,
        )


class IntrospectionTokenVerifier(TokenVerifier):
    """Validate opaque bearer tokens with RFC 7662 introspection.

    Tokens are cached only by SHA-256 digest. Introspection failures fail
    closed, and neither tokens nor introspection payloads are logged.
    """

    def __init__(
        self,
        introspection_url: str,
        *,
        client_id: str | None = None,
        client_secret: str | None = None,
        auth_method: str = "client_secret_basic",
        issuer_url: str | None = None,
        resource_url: str | None = None,
        timeout: float = 10.0,
        cache_ttl: float = 60.0,
        cache_max_entries: int = 1024,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Any = None,
    ) -> None:
        self._url = introspection_url
        self._client_id = client_id
        self._client_secret = client_secret
        self._auth_method = auth_method
        self._issuer_url = issuer_url
        self._resource_url = resource_url
        self._timeout = timeout
        self._cache_ttl = cache_ttl
        self._cache_max_entries = max(0, int(cache_max_entries))
        self._cache_operations = 0
        self._transport = transport
        # Introspection ``exp`` values are Unix timestamps, so the default clock
        # must be wall-clock time rather than a monotonic counter.
        self._clock = clock or time.time
        self._client: httpx.AsyncClient | None = None
        self._cache: dict[str, tuple[float, AccessToken | None]] = {}

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self._timeout,
                transport=self._transport,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _purge_expired(self, now: float | None = None) -> None:
        current = self._clock() if now is None else now
        expired = [
            key
            for key, (expires_at, _) in self._cache.items()
            if expires_at <= current
        ]
        for key in expired:
            self._cache.pop(key, None)

    def _maybe_purge(self) -> None:
        self._cache_operations += 1
        if (
            self._cache_operations % 32 == 0
            or len(self._cache) > self._cache_max_entries
        ):
            self._purge_expired()

    def _cache_get(
        self, digest: str, token: str
    ) -> AccessToken | None | object:
        self._maybe_purge()
        cached = self._cache.get(digest)
        if cached is None:
            return _MISSING
        expires_at, value = cached
        if self._clock() >= expires_at:
            self._cache.pop(digest, None)
            return _MISSING
        if value is None:
            return None
        # The cache stores a redacted token; restore the presented bearer only
        # for this caller so raw credentials never persist in the cache.
        return value.model_copy(update={"token": token})

    def _cache_put(
        self, digest: str, value: AccessToken | None, expires_at: float
    ) -> None:
        if self._cache_max_entries <= 0:
            return
        self._maybe_purge()
        self._purge_expired()
        stored = value
        if value is not None:
            stored = value.model_copy(update={"token": ""})
        if digest not in self._cache:
            while len(self._cache) >= self._cache_max_entries:
                oldest = next(iter(self._cache))
                self._cache.pop(oldest, None)
        self._cache[digest] = (expires_at, stored)

    async def _introspect(self, token: str) -> AccessToken | None:
        data: dict[str, str] = {
            "token": token,
            "token_type_hint": "access_token",
        }
        auth: Any = None
        if self._auth_method == "client_secret_basic":
            if not (self._client_id and self._client_secret):
                return None
            auth = httpx.BasicAuth(self._client_id, self._client_secret)
        elif self._auth_method == "client_secret_post":
            if not (self._client_id and self._client_secret):
                return None
            data["client_id"] = self._client_id
            data["client_secret"] = self._client_secret
        elif self._auth_method != "none":
            return None

        try:
            client = await self._http()
            response: httpx.Response | None = None
            for attempt in range(2):
                response = await client.post(
                    self._url,
                    data=data,
                    auth=auth,
                    headers={"Accept": "application/json"},
                )
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt == 0:
                        await asyncio.sleep(0)
                        continue
                break
            if response is None or response.status_code != 200:
                return None
            payload = response.json()
        except (httpx.HTTPError, OSError, ValueError):
            return None

        if not isinstance(payload, dict) or payload.get("active") is not True:
            return None

        now = self._clock()
        expires_at: int | None = None
        if "exp" in payload:
            try:
                expires_at = int(payload["exp"])
            except (TypeError, ValueError):
                return None
            if now >= expires_at:
                return None

        if (
            "iss" in payload
            and self._issuer_url is not None
            and payload.get("iss") != self._issuer_url
        ):
            return None

        scopes: list[str] = []
        scope_value = payload.get("scope")
        if isinstance(scope_value, str):
            scopes = scope_value.split()
        else:
            scp = payload.get("scp")
            if isinstance(scp, list):
                scopes = [item for item in scp if isinstance(item, str)]

        resource: str | None = None
        audience = payload.get("aud")
        expected_resource = (
            _normalize_resource_url(self._resource_url)
            if self._resource_url
            else None
        )
        if isinstance(audience, str):
            if (
                expected_resource is not None
                and _normalize_resource_url(audience) == expected_resource
            ):
                resource = self._resource_url
            else:
                resource = audience
        elif isinstance(audience, list):
            audiences = [item for item in audience if isinstance(item, str)]
            if expected_resource is not None and any(
                _normalize_resource_url(item) == expected_resource
                for item in audiences
            ):
                resource = self._resource_url
            elif audiences:
                resource = audiences[0]

        client_id = payload.get("client_id")
        if not isinstance(client_id, str) or not client_id:
            # The introspection client is not necessarily the token's client.
            client_id = "introspection"
        subject = payload.get("sub")
        if not isinstance(subject, str):
            subject = None
        claims = {
            key: payload[key]
            for key in ("iss", "sub", "aud")
            if key in payload
        }
        return AccessToken(
            token=token,
            client_id=client_id,
            scopes=scopes,
            expires_at=expires_at,
            resource=resource,
            subject=subject,
            claims=claims or None,
        )

    async def verify_token(self, token: str) -> AccessToken | None:
        if not token:
            return None
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        cached = self._cache_get(digest, token)
        if cached is not _MISSING:
            return cached  # type: ignore[return-value]

        result = await self._introspect(token)
        if self._cache_ttl > 0:
            now = self._clock()
            if result is None:
                self._cache_put(digest, None, now + min(5.0, self._cache_ttl))
            else:
                lifetime = self._cache_ttl
                if result.expires_at is not None:
                    lifetime = min(lifetime, result.expires_at - now)
                if lifetime > 0:
                    self._cache_put(digest, result, now + lifetime)
        return result


class CompositeTokenVerifier(TokenVerifier):
    """Try child verifiers in order; the first acceptance wins."""

    def __init__(self, verifiers: list[TokenVerifier]):
        self._verifiers = list(verifiers)

    async def verify_token(self, token: str) -> AccessToken | None:
        for verifier in self._verifiers:
            result = await verifier.verify_token(token)
            if result is not None:
                return result
        return None

    async def aclose(self) -> None:
        for verifier in self._verifiers:
            close = getattr(verifier, "aclose", None)
            if close is None:
                continue
            try:
                await close()
            except Exception:
                pass


def build_http_auth(
    config: HttpAuthConfig,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[AuthSettings, TokenVerifier]:
    """Build MCP resource-server auth settings and token verifier."""

    settings = AuthSettings(
        issuer_url=AnyHttpUrl(config.issuer_url),
        resource_server_url=AnyHttpUrl(config.resource_url),
        required_scopes=list(config.required_scopes),
        validate_token_resource=config.validate_token_resource,
        scopes_supported=list(config.required_scopes) or None,
    )

    verifiers: list[TokenVerifier] = []
    if config.token:
        verifiers.append(
            StaticTokenVerifier(
                config.token,
                scopes=config.required_scopes,
                resource=config.resource_url,
            )
        )
    if config.introspection_url:
        verifiers.append(
            IntrospectionTokenVerifier(
                config.introspection_url,
                client_id=config.introspection_client_id,
                client_secret=config.introspection_client_secret,
                auth_method=config.introspection_auth_method,
                issuer_url=config.issuer_url,
                resource_url=config.resource_url,
                timeout=config.introspection_timeout,
                cache_ttl=config.introspection_cache_ttl,
                transport=transport,
            )
        )
    if not verifiers:
        raise ValueError(
            "HTTP authentication requires a static token or an "
            "introspection URL"
        )
    verifier: TokenVerifier = (
        verifiers[0] if len(verifiers) == 1 else CompositeTokenVerifier(verifiers)
    )
    return settings, verifier
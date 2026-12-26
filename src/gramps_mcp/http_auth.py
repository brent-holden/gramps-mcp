from __future__ import annotations

import asyncio
import hashlib
import secrets
import time
from collections.abc import Callable, Sequence
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
import jwt
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from pydantic import AnyHttpUrl

from .config import (
    DEFAULT_JWT_ALGORITHMS,
    JWT_ASYMMETRIC_ALGORITHMS,
    HttpAuthConfig,
    validate_http_auth_url,
)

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


def _normalize_jwt_audience(value: str) -> str | None:
    """Normalize an RFC 8707 resource indicator for exact comparison.

    Query and path are significant, at most one trailing slash is ignored,
    and userinfo or fragment components are rejected rather than silently
    discarded.  Opaque non-URL identifiers are compared as-is with the same
    single-trailing-slash tolerance.
    """

    cleaned = value.strip()
    try:
        parsed = urlsplit(cleaned)
        # Fragments are never valid resource-indicator components.  An
        # empty query delimiter is rejected too rather than being treated
        # as equivalent to an absent query.
        if "#" in cleaned or ("?" in cleaned and not parsed.query):
            return None
        if not parsed.scheme or not parsed.netloc:
            return cleaned[:-1] if cleaned.endswith("/") else cleaned
        if parsed.username is not None or parsed.password is not None:
            return None
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = parsed.port
    except ValueError:
        return None
    default_port = (scheme == "https" and port == 443) or (
        scheme == "http" and port == 80
    )
    netloc = host
    if port is not None and not default_port:
        netloc = f"{netloc}:{port}"
    path = parsed.path
    if path.endswith("/"):
        path = path[:-1]
    return urlunsplit((scheme, netloc, path, parsed.query, ""))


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
            claims={"auth_method": "static"},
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
        claims["auth_method"] = "introspection"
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


class JwtTokenVerifier(TokenVerifier):
    """Validate JWT access tokens using OIDC discovery and JWKS.

    Keys are fetched asynchronously through ``httpx`` with an injectable
    transport.  The JWKS cache is bounded by a TTL, refreshes are
    single-flight per verifier, forced refreshes are rate-limited, and
    unknown key IDs are negatively cached so attacker-controlled ``kid``
    values cannot amplify outbound fetches.  Tokens and key material are
    never logged.
    """

    def __init__(
        self,
        issuer_url: str,
        resource_url: str | None = None,
        *,
        discovery_url: str | None = None,
        jwks_url: str | None = None,
        audience: str | Sequence[str] | None = None,
        algorithms: Sequence[str] | None = None,
        clock_skew: float = 60.0,
        jwks_cache_ttl: float = 300.0,
        jwks_min_refresh_interval: float = 30.0,
        jwks_negative_ttl: float = 30.0,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] | None = None,
        negative_cache_max_entries: int = 1024,
    ) -> None:
        issuer = (issuer_url or "").strip()
        if not issuer:
            raise ValueError("JWT issuer URL is required")
        self._issuer = issuer
        self._resource = (resource_url or "").strip() or None
        if audience is None:
            expected_audience: tuple[str, ...] = (
                (self._resource,) if self._resource else ()
            )
        elif isinstance(audience, str):
            expected_audience = (audience,)
        else:
            expected_audience = tuple(
                item for item in audience if isinstance(item, str)
            )
        if not expected_audience or any(
            not item.strip() for item in expected_audience
        ):
            raise ValueError(
                "JWT audience must default to the resource URL or be "
                "configured explicitly"
            )
        self._audience = expected_audience
        selected_algorithms = tuple(
            algorithms if algorithms is not None else DEFAULT_JWT_ALGORITHMS
        )
        if not selected_algorithms:
            raise ValueError("at least one JWT algorithm is required")
        invalid = [
            algorithm
            for algorithm in selected_algorithms
            if algorithm not in JWT_ASYMMETRIC_ALGORITHMS
        ]
        if invalid:
            raise ValueError(
                "JWT algorithms must be asymmetric; rejected: "
                + ", ".join(invalid)
            )
        self._algorithms = selected_algorithms
        self._clock_skew = max(0.0, float(clock_skew))
        self._cache_ttl = max(0.0, float(jwks_cache_ttl))
        self._min_refresh_interval = max(
            0.0, float(jwks_min_refresh_interval)
        )
        self._negative_ttl = max(0.0, float(jwks_negative_ttl))
        self._negative_max_entries = max(0, int(negative_cache_max_entries))
        self._timeout = timeout
        self._transport = transport
        # Cache/refresh timing is monotonic; token time claims use the wall
        # clock inside PyJWT.
        self._clock = clock or time.monotonic
        self._discovery_url = (
            discovery_url.strip()
            if isinstance(discovery_url, str) and discovery_url.strip()
            else issuer.rstrip("/") + "/.well-known/openid-configuration"
        )
        self._jwks_url = (
            jwks_url.strip()
            if isinstance(jwks_url, str) and jwks_url.strip()
            else None
        )
        if self._jwks_url:
            validate_http_auth_url(self._jwks_url, "JWKS URL")
        else:
            validate_http_auth_url(
                self._discovery_url, "OIDC discovery URL"
            )
        self._client: httpx.AsyncClient | None = None
        self._keys: dict[str, Any] = {}
        self._keys_expires_at = 0.0
        self._discovered_jwks_url: str | None = None
        self._discovery_expires_at = 0.0
        self._last_attempt: float | None = None
        self._negative: dict[str, float] = {}
        self._refresh_lock = asyncio.Lock()

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self._timeout,
                transport=self._transport,
                follow_redirects=False,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _get_json(self, url: str) -> dict[str, Any]:
        client = await self._http()
        response = await client.get(
            url, headers={"Accept": "application/json"}
        )
        if response.status_code != 200:
            raise ValueError("OIDC/JWKS endpoint returned an error")
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("OIDC/JWKS response must be a JSON object")
        return payload

    async def _resolve_jwks_url(self) -> str:
        if self._jwks_url:
            return self._jwks_url
        now = self._clock()
        if (
            self._discovered_jwks_url is not None
            and now < self._discovery_expires_at
        ):
            return self._discovered_jwks_url
        payload = await self._get_json(self._discovery_url)
        jwks_uri = payload.get("jwks_uri")
        if not isinstance(jwks_uri, str) or not jwks_uri.strip():
            raise ValueError("OIDC discovery metadata has no jwks_uri")
        jwks_uri = jwks_uri.strip()
        validate_http_auth_url(jwks_uri, "OIDC jwks_uri")
        discovered_issuer = payload.get("issuer")
        if (
            discovered_issuer is not None
            and discovered_issuer != self._issuer
        ):
            raise ValueError("OIDC discovery issuer does not match")
        self._discovered_jwks_url = jwks_uri
        self._discovery_expires_at = now + self._cache_ttl
        return jwks_uri

    async def _fetch_keys(self) -> dict[str, Any]:
        payload = await self._get_json(await self._resolve_jwks_url())
        raw_keys = payload.get("keys")
        if not isinstance(raw_keys, list):
            raise ValueError("JWKS response has no keys array")
        keys: dict[str, Any] = {}
        for entry in raw_keys:
            if not isinstance(entry, dict):
                continue
            kid = entry.get("kid")
            if not isinstance(kid, str) or not kid:
                continue
            if entry.get("kty") == "oct":
                # Never let symmetric JWKS entries participate in an
                # asymmetric verification policy.
                continue
            if entry.get("use") not in (None, "sig"):
                continue
            key_ops = entry.get("key_ops")
            if key_ops is not None and (
                not isinstance(key_ops, list) or "verify" not in key_ops
            ):
                continue
            key_alg = entry.get("alg")
            if isinstance(key_alg, str) and (
                key_alg not in self._algorithms
                or key_alg == "none"
                or key_alg.startswith("HS")
            ):
                continue
            try:
                jwk = jwt.PyJWK(entry)
            except Exception:
                continue
            if jwk.key is not None:
                keys[kid] = jwk.key
        return keys

    def _purge_negative(self, now: float) -> None:
        expired = [
            kid for kid, expires_at in self._negative.items()
            if expires_at <= now
        ]
        for kid in expired:
            self._negative.pop(kid, None)

    def _negative_hit(self, kid: str, now: float) -> bool:
        expires_at = self._negative.get(kid)
        if expires_at is None:
            return False
        if expires_at <= now:
            self._negative.pop(kid, None)
            return False
        return True

    def _negative_put(self, kid: str, now: float) -> None:
        if self._negative_ttl <= 0 or self._negative_max_entries <= 0:
            return
        self._purge_negative(now)
        if kid not in self._negative:
            while len(self._negative) >= self._negative_max_entries:
                oldest = next(iter(self._negative))
                self._negative.pop(oldest, None)
        self._negative[kid] = now + self._negative_ttl

    async def _refresh(self, *, force: bool, kid: str) -> bool:
        """Refresh JWKS once, returning whether the cache is usable."""

        async with self._refresh_lock:
            now = self._clock()
            cache_valid = now < self._keys_expires_at
            if cache_valid and (not force or kid in self._keys):
                return True
            if (
                self._last_attempt is not None
                and now - self._last_attempt < self._min_refresh_interval
            ):
                return False
            self._last_attempt = now
            try:
                keys = await self._fetch_keys()
            except Exception:
                # Fail closed.  The minimum refresh interval also throttles
                # retries during an IdP outage.
                return False
            self._keys = keys
            self._keys_expires_at = now + self._cache_ttl
            self._negative.clear()
            return True

    async def _key_for(self, kid: str) -> Any | None:
        now = self._clock()
        cache_valid = now < self._keys_expires_at
        if cache_valid:
            key = self._keys.get(kid)
            if key is not None:
                return key
            if self._negative_hit(kid, now):
                return None
        refreshed = await self._refresh(force=cache_valid, kid=kid)
        if not refreshed:
            if cache_valid:
                # The cached JWKS is authoritative for this interval; an
                # unknown kid cannot be fixed by another immediate fetch.
                self._negative_put(kid, self._clock())
            return None
        now = self._clock()
        key = self._keys.get(kid)
        if key is None:
            self._negative_put(kid, now)
        return key

    @staticmethod
    def _scopes_for(claims: dict[str, Any]) -> list[str]:
        scope = claims.get("scope")
        if isinstance(scope, str):
            return scope.split()
        if isinstance(scope, list):
            return [item for item in scope if isinstance(item, str)]
        scp = claims.get("scp")
        if isinstance(scp, str):
            return scp.split()
        if isinstance(scp, list):
            return [item for item in scp if isinstance(item, str)]
        return []

    def _audience_matches(self, claims: dict[str, Any]) -> bool:
        audience = claims.get("aud")
        if isinstance(audience, str):
            audiences = [audience]
        elif isinstance(audience, list) and all(
            isinstance(item, str) for item in audience
        ):
            audiences = audience
        else:
            return False
        if not audiences:
            return False
        expected: set[str] = set()
        for item in self._audience:
            normalized = _normalize_jwt_audience(item)
            if normalized is None:
                return False
            expected.add(normalized)
        for item in audiences:
            normalized = _normalize_jwt_audience(item)
            if normalized is not None and normalized in expected:
                return True
        return False

    async def verify_token(self, token: str) -> AccessToken | None:
        if not token or not isinstance(token, str):
            return None
        try:
            header = jwt.get_unverified_header(token)
        except Exception:
            return None
        algorithm = header.get("alg")
        kid = header.get("kid")
        if not isinstance(algorithm, str) or algorithm not in self._algorithms:
            return None
        if algorithm == "none" or algorithm.startswith("HS"):
            return None
        if not isinstance(kid, str) or not kid:
            return None
        key = await self._key_for(kid)
        if key is None:
            return None
        try:
            claims = jwt.decode(
                token,
                key=key,
                algorithms=list(self._algorithms),
                issuer=self._issuer,
                leeway=self._clock_skew,
                options={
                    "require": ["exp", "iss", "aud", "sub"],
                    # Audience is checked below with RFC 8707-style URL
                    # normalization (string or list claim).
                    "verify_aud": False,
                },
            )
        except Exception:
            return None
        if not isinstance(claims, dict) or not self._audience_matches(claims):
            return None
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject.strip():
            return None
        client_id = claims.get("client_id") or claims.get("azp") or "jwt"
        if not isinstance(client_id, str) or not client_id:
            client_id = "jwt"
        try:
            expires_at = int(claims["exp"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        access_claims = dict(claims)
        # A token cannot choose its own verifier/auth method.
        access_claims["auth_method"] = "jwt"
        return AccessToken(
            token=token,
            client_id=client_id,
            scopes=self._scopes_for(claims),
            expires_at=expires_at,
            resource=self._resource,
            subject=subject,
            claims=access_claims,
        )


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
    if config.jwt_enabled:
        verifiers.append(
            JwtTokenVerifier(
                config.issuer_url,
                config.resource_url,
                discovery_url=config.jwt_discovery_url,
                jwks_url=config.jwks_url,
                audience=config.jwt_audience_value,
                algorithms=config.jwt_algorithms,
                clock_skew=config.jwt_clock_skew,
                jwks_cache_ttl=config.jwks_cache_ttl,
                jwks_min_refresh_interval=(
                    config.jwks_min_refresh_interval
                ),
                jwks_negative_ttl=config.jwks_negative_ttl,
                transport=transport,
            )
        )
    if not verifiers:
        raise ValueError(
            "HTTP authentication requires a static token, an "
            "introspection URL, or JWT/JWKS"
        )
    verifier: TokenVerifier = (
        verifiers[0] if len(verifiers) == 1 else CompositeTokenVerifier(verifiers)
    )
    return settings, verifier
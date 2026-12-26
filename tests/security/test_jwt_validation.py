from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import time
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from gramps_mcp.http_auth import JwtTokenVerifier

ISSUER = "https://idp.example.com"
RESOURCE = "https://mcp.example.com"
DISCOVERY_URL = f"{ISSUER}/.well-known/openid-configuration"
JWKS_URL = f"{ISSUER}/jwks"


def _rsa_key(kid: str = "rsa-1") -> tuple[bytes, dict[str, Any]]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update({"kid": kid, "use": "sig", "alg": "RS256"})
    public_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return private_pem, {"jwk": jwk, "public_pem": public_pem}


def _ec_key(kid: str = "ec-1") -> tuple[bytes, dict[str, Any]]:
    key = ec.generate_private_key(ec.SECP256R1())
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(key.public_key()))
    jwk.update({"kid": kid, "use": "sig", "alg": "ES256"})
    return private_pem, {"jwk": jwk}


def _mint(
    key: bytes,
    *,
    kid: str | None = "rsa-1",
    algorithm: str = "RS256",
    **overrides: Any,
) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "sub": "user-1",
        "aud": RESOURCE,
        "exp": now + 300,
        "iat": now,
        "nbf": now - 1,
        "scope": "gramps read",
    }
    claims.update(overrides)
    headers = {"kid": kid} if kid is not None else {}
    return jwt.encode(claims, key, algorithm=algorithm, headers=headers)


def _transport(
    keys: list[dict[str, Any]],
    *,
    calls: list[str] | None = None,
    fail_discovery: bool = False,
    fail_jwks: bool = False,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request.url.path)
        if request.url.path == "/.well-known/openid-configuration":
            if fail_discovery:
                return httpx.Response(500, json={"error": "outage"})
            return httpx.Response(
                200, json={"issuer": ISSUER, "jwks_uri": JWKS_URL}
            )
        if request.url.path == "/jwks":
            if fail_jwks:
                return httpx.Response(503, json={"error": "outage"})
            return httpx.Response(200, json={"keys": keys})
        return httpx.Response(404, json={"error": "not found"})

    return httpx.MockTransport(handler)


@pytest.mark.anyio
async def test_valid_rsa_and_ec_tokens_map_identity_and_scopes():
    rsa_private, rsa_material = _rsa_key()
    ec_private, ec_material = _ec_key()
    verifier = JwtTokenVerifier(
        ISSUER,
        RESOURCE,
        transport=_transport([rsa_material["jwk"], ec_material["jwk"]]),
    )
    try:
        rsa_token = await verifier.verify_token(_mint(rsa_private))
        ec_token = await verifier.verify_token(
            _mint(ec_private, kid="ec-1", algorithm="ES256")
        )
    finally:
        await verifier.aclose()

    assert rsa_token is not None
    assert rsa_token.subject == "user-1"
    assert rsa_token.client_id == "jwt"
    assert rsa_token.scopes == ["gramps", "read"]
    assert rsa_token.resource == RESOURCE
    assert rsa_token.claims is not None
    assert rsa_token.claims["auth_method"] == "jwt"
    assert rsa_token.claims["iss"] == ISSUER
    assert rsa_token.claims["sub"] == "user-1"
    assert rsa_token.expires_at is not None

    assert ec_token is not None
    assert ec_token.subject == "user-1"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("claim", "expected"),
    [
        ({"scope": "gramps read"}, ["gramps", "read"]),
        ({"scope": ["gramps", "read"]}, ["gramps", "read"]),
        ({"scp": ["gramps", "read"]}, ["gramps", "read"]),
        ({"scp": "gramps read"}, ["gramps", "read"]),
    ],
)
async def test_scope_and_scp_claim_variants(claim, expected):
    private, material = _rsa_key()
    verifier = JwtTokenVerifier(
        ISSUER, RESOURCE, transport=_transport([material["jwk"]])
    )
    try:
        token = await verifier.verify_token(_mint(private, **claim))
    finally:
        await verifier.aclose()
    assert token is not None
    assert token.scopes == expected


@pytest.mark.anyio
async def test_issuer_audience_and_normalized_resource_are_enforced():
    private, material = _rsa_key()
    verifier = JwtTokenVerifier(
        ISSUER, RESOURCE, transport=_transport([material["jwk"]])
    )
    try:
        assert await verifier.verify_token(_mint(private, iss="https://evil")) is None
        assert (
            await verifier.verify_token(_mint(private, aud="https://evil"))
            is None
        )
        accepted = await verifier.verify_token(
            _mint(
                private,
                aud=["https://other.example.com", "https://MCP.EXAMPLE.COM/"],
            )
        )
        overridden = JwtTokenVerifier(
            ISSUER,
            RESOURCE,
            audience="api://gramps",
            transport=_transport([material["jwk"]]),
        )
        try:
            assert (
                await overridden.verify_token(_mint(private, aud="api://gramps"))
                is not None
            )
            assert await overridden.verify_token(_mint(private)) is None
        finally:
            await overridden.aclose()
    finally:
        await verifier.aclose()
    assert accepted is not None
    assert accepted.resource == RESOURCE


@pytest.mark.anyio
async def test_audience_rejects_query_fragment_userinfo_and_extra_slashes():
    private, material = _rsa_key()
    verifier = JwtTokenVerifier(
        ISSUER,
        "https://mcp.example.com/mcp",
        transport=_transport([material["jwk"]]),
    )
    try:
        assert (
            await verifier.verify_token(
                _mint(private, aud="https://mcp.example.com/mcp?tenant=other")
            )
            is None
        )
        assert (
            await verifier.verify_token(
                _mint(private, aud="https://mcp.example.com/mcp#frag")
            )
            is None
        )
        assert (
            await verifier.verify_token(
                _mint(private, aud="https://mcp.example.com/mcp#")
            )
            is None
        )
        assert (
            await verifier.verify_token(
                _mint(private, aud="https://mcp.example.com/mcp?")
            )
            is None
        )
        assert (
            await verifier.verify_token(
                _mint(private, aud="https://mcp.example.com/mcp//")
            )
            is None
        )
        # Exactly one trailing slash is normalized; the configured path is
        # otherwise significant.
        assert (
            await verifier.verify_token(
                _mint(private, aud="https://mcp.example.com/mcp/")
            )
            is not None
        )
        assert (
            await verifier.verify_token(
                _mint(private, aud="https://mcp.example.com/other")
            )
            is None
        )
    finally:
        await verifier.aclose()

    no_path = JwtTokenVerifier(
        ISSUER,
        "https://mcp.example.com",
        transport=_transport([material["jwk"]]),
    )
    try:
        assert (
            await no_path.verify_token(
                _mint(private, aud="https://user@mcp.example.com")
            )
            is None
        )
        assert (
            await no_path.verify_token(
                _mint(private, aud="https://user:pw@mcp.example.com")
            )
            is None
        )
    finally:
        await no_path.aclose()


@pytest.mark.anyio
async def test_audience_query_is_significant_when_configured():
    private, material = _rsa_key()
    verifier = JwtTokenVerifier(
        ISSUER,
        "https://mcp.example.com/mcp?tenant=a",
        transport=_transport([material["jwk"]]),
    )
    try:
        assert (
            await verifier.verify_token(
                _mint(
                    private,
                    aud="https://mcp.example.com/mcp?tenant=a",
                )
            )
            is not None
        )
        assert (
            await verifier.verify_token(
                _mint(
                    private,
                    aud="https://mcp.example.com/mcp?tenant=b",
                )
            )
            is None
        )
        assert (
            await verifier.verify_token(
                _mint(private, aud="https://mcp.example.com/mcp")
            )
            is None
        )
    finally:
        await verifier.aclose()


@pytest.mark.anyio
async def test_time_claims_and_missing_subject_are_enforced():
    private, material = _rsa_key()
    verifier = JwtTokenVerifier(
        ISSUER,
        RESOURCE,
        clock_skew=0,
        transport=_transport([material["jwk"]]),
    )
    now = int(time.time())
    try:
        assert await verifier.verify_token(_mint(private, exp=now - 30)) is None
        assert await verifier.verify_token(_mint(private, nbf=now + 300)) is None
        assert await verifier.verify_token(_mint(private, iat=now + 300)) is None
        assert await verifier.verify_token(_mint(private, sub="")) is None
        assert await verifier.verify_token(_mint(private, sub=None)) is None
        without_sub = jwt.encode(
            {
                "iss": ISSUER,
                "aud": RESOURCE,
                "exp": now + 300,
                "iat": now,
            },
            private,
            algorithm="RS256",
            headers={"kid": "rsa-1"},
        )
        assert await verifier.verify_token(without_sub) is None
        assert await verifier.verify_token(_mint(private, kid=None)) is None
    finally:
        await verifier.aclose()


@pytest.mark.anyio
async def test_bad_signature_none_and_algorithm_confusion_are_rejected():
    private, material = _rsa_key()
    other_private, _ = _rsa_key("other")
    verifier = JwtTokenVerifier(
        ISSUER, RESOURCE, transport=_transport([material["jwk"]])
    )
    try:
        assert (
            await verifier.verify_token(_mint(other_private, kid="rsa-1"))
            is None
        )
        none_token = jwt.encode(
            {
                "iss": ISSUER,
                "sub": "user-1",
                "aud": RESOURCE,
                "exp": int(time.time()) + 300,
                "iat": int(time.time()),
            },
            None,
            algorithm="none",
            headers={"kid": "rsa-1"},
        )
        assert await verifier.verify_token(none_token) is None
        # Algorithm confusion: HMAC-SHA256 using the RSA public key bytes as
        # the shared secret.  PyJWT refuses to mint this itself, so build
        # the compact JWS directly.
        def _b64url(value: bytes) -> str:
            return base64.urlsafe_b64encode(value).rstrip(b"=").decode()

        header = _b64url(json.dumps({"alg": "HS256", "kid": "rsa-1"}).encode())
        payload = _b64url(
            json.dumps(
                {
                    "iss": ISSUER,
                    "sub": "user-1",
                    "aud": RESOURCE,
                    "exp": int(time.time()) + 300,
                    "iat": int(time.time()),
                }
            ).encode()
        )
        signing_input = f"{header}.{payload}"
        signature = hmac.new(
            material["public_pem"],
            signing_input.encode(),
            hashlib.sha256,
        ).digest()
        confused = f"{signing_input}.{_b64url(signature)}"
        assert await verifier.verify_token(confused) is None
    finally:
        await verifier.aclose()


@pytest.mark.anyio
async def test_unknown_kid_refresh_is_rate_limited_and_negative_cached():
    private, material = _rsa_key()
    calls: list[str] = []
    clock = [1000.0]
    verifier = JwtTokenVerifier(
        ISSUER,
        RESOURCE,
        jwks_min_refresh_interval=30,
        jwks_negative_ttl=0,
        transport=_transport([material["jwk"]], calls=calls),
        clock=lambda: clock[0],
    )
    try:
        assert await verifier.verify_token(_mint(private)) is not None
        jwks_calls = calls.count("/jwks")
        assert jwks_calls == 1

        for index in range(100):
            assert (
                await verifier.verify_token(
                    _mint(private, kid=f"random-{index}")
                )
                is None
            )
        assert calls.count("/jwks") == jwks_calls

        clock[0] += 31
        assert (
            await verifier.verify_token(_mint(private, kid="random-new"))
            is None
        )
        assert calls.count("/jwks") == jwks_calls + 1

        # Still inside the minimum interval: no second outbound refresh.
        assert (
            await verifier.verify_token(_mint(private, kid="random-other"))
            is None
        )
        assert calls.count("/jwks") == jwks_calls + 1
    finally:
        await verifier.aclose()


@pytest.mark.anyio
async def test_negative_cache_suppresses_repeated_unknown_kid():
    private, material = _rsa_key()
    calls: list[str] = []
    clock = [1000.0]
    verifier = JwtTokenVerifier(
        ISSUER,
        RESOURCE,
        jwks_min_refresh_interval=0,
        jwks_negative_ttl=30,
        transport=_transport([material["jwk"]], calls=calls),
        clock=lambda: clock[0],
    )
    try:
        assert await verifier.verify_token(_mint(private)) is not None
        assert calls.count("/jwks") == 1
        for _ in range(5):
            assert (
                await verifier.verify_token(_mint(private, kid="missing"))
                is None
            )
        assert calls.count("/jwks") == 2
        clock[0] += 31
        assert (
            await verifier.verify_token(_mint(private, kid="missing"))
            is None
        )
        assert calls.count("/jwks") == 3
    finally:
        await verifier.aclose()


@pytest.mark.anyio
async def test_key_rotation_replaces_cached_keys():
    private_one, material_one = _rsa_key("key-1")
    private_two, material_two = _rsa_key("key-2")
    current = [material_one["jwk"]]
    clock = [1000.0]
    verifier = JwtTokenVerifier(
        ISSUER,
        RESOURCE,
        jwks_min_refresh_interval=0,
        transport=_transport(current),
        clock=lambda: clock[0],
    )
    try:
        assert (
            await verifier.verify_token(_mint(private_one, kid="key-1"))
            is not None
        )
        current[:] = [material_two["jwk"]]
        clock[0] += 1
        assert (
            await verifier.verify_token(_mint(private_two, kid="key-2"))
            is not None
        )
        assert (
            await verifier.verify_token(_mint(private_one, kid="key-1"))
            is None
        )
    finally:
        await verifier.aclose()


@pytest.mark.anyio
async def test_discovery_and_jwks_outages_fail_closed_then_recover():
    private, material = _rsa_key()
    clock = [1000.0]
    state = {"fail_discovery": True, "fail_jwks": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.well-known/openid-configuration":
            if state["fail_discovery"]:
                return httpx.Response(500, json={})
            return httpx.Response(
                200, json={"issuer": ISSUER, "jwks_uri": JWKS_URL}
            )
        if request.url.path == "/jwks":
            if state["fail_jwks"]:
                return httpx.Response(503, json={})
            return httpx.Response(200, json={"keys": [material["jwk"]]})
        return httpx.Response(404, json={})

    verifier = JwtTokenVerifier(
        ISSUER,
        RESOURCE,
        jwks_min_refresh_interval=30,
        transport=httpx.MockTransport(handler),
        clock=lambda: clock[0],
    )
    try:
        assert await verifier.verify_token(_mint(private)) is None
        state["fail_discovery"] = False
        state["fail_jwks"] = True
        clock[0] += 31
        assert await verifier.verify_token(_mint(private)) is None
        state["fail_jwks"] = False
        clock[0] += 31
        assert await verifier.verify_token(_mint(private)) is not None
    finally:
        await verifier.aclose()


@pytest.mark.anyio
async def test_explicit_jwks_url_skips_discovery():
    private, material = _rsa_key()
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/jwks":
            return httpx.Response(200, json={"keys": [material["jwk"]]})
        return httpx.Response(500, json={})

    verifier = JwtTokenVerifier(
        ISSUER,
        RESOURCE,
        jwks_url=JWKS_URL,
        transport=httpx.MockTransport(handler),
    )
    try:
        assert await verifier.verify_token(_mint(private)) is not None
    finally:
        await verifier.aclose()
    assert calls == ["/jwks"]


def test_jwt_only_config_satisfies_per_user_subject_requirement():
    from gramps_mcp.config import HttpAuthConfig, IdentityConfig
    from gramps_mcp.identity import validate_identity_config

    identity = IdentityConfig(mode="per-user")
    config = HttpAuthConfig(
        jwt_enabled=True,
        issuer_url=ISSUER,
        resource_url=RESOURCE,
    )
    assert (
        validate_identity_config(
            identity, config, transport="streamable-http"
        )
        is identity
    )

    with pytest.raises(ValueError, match="subject"):
        validate_identity_config(
            identity,
            HttpAuthConfig(
                jwt_enabled=True,
                jwt_require_subject=False,
                issuer_url=ISSUER,
                resource_url=RESOURCE,
            ),
            transport="streamable-http",
        )


@pytest.mark.parametrize("algorithm", ["HS256", "HS384", "HS512", "none"])
def test_jwt_algorithms_reject_symmetric_and_none(algorithm):
    with pytest.raises(ValueError, match="asymmetric"):
        JwtTokenVerifier(
            ISSUER,
            RESOURCE,
            jwks_url=JWKS_URL,
            algorithms=[algorithm],
        )


class _AsyncJWKSTransport(httpx.AsyncBaseTransport):
    """Deterministic async transport that records JWKS fetch concurrency."""

    def __init__(
        self,
        keys: list[dict[str, Any]],
        *,
        delay: float = 0.01,
        fail_jwks: bool = False,
    ) -> None:
        self._keys = keys
        self._delay = delay
        self._fail_jwks = fail_jwks
        self.jwks_calls = 0
        self.in_flight = 0
        self.max_in_flight = 0

    async def handle_async_request(
        self, request: httpx.Request
    ) -> httpx.Response:
        if request.url.path == "/.well-known/openid-configuration":
            return httpx.Response(
                200, json={"issuer": ISSUER, "jwks_uri": JWKS_URL}
            )
        if request.url.path != "/jwks":
            return httpx.Response(404, json={})
        self.jwks_calls += 1
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(self._delay)
            if self._fail_jwks:
                return httpx.Response(503, json={"error": "outage"})
            return httpx.Response(200, json={"keys": self._keys})
        finally:
            self.in_flight -= 1


@pytest.mark.anyio
async def test_required_claims_and_subject_shape_are_enforced():
    private, material = _rsa_key()
    verifier = JwtTokenVerifier(
        ISSUER, RESOURCE, transport=_transport([material["jwk"]])
    )
    now = int(time.time())
    complete = {
        "iss": ISSUER,
        "sub": "user-1",
        "aud": RESOURCE,
        "exp": now + 300,
        "iat": now,
    }
    try:
        for missing in ("iss", "aud", "exp", "sub"):
            claims = dict(complete)
            claims.pop(missing)
            token = jwt.encode(
                claims,
                private,
                algorithm="RS256",
                headers={"kid": "rsa-1"},
            )
            assert await verifier.verify_token(token) is None

        # nbf/iat are validated when present but are not mandatory.
        assert await verifier.verify_token(
            jwt.encode(
                complete,
                private,
                algorithm="RS256",
                headers={"kid": "rsa-1"},
            )
        ) is not None

        assert await verifier.verify_token(_mint(private, sub=123)) is None
        assert await verifier.verify_token(_mint(private, sub="   ")) is None
        # PyJWT refuses to mint a non-string issuer, so only the audience
        # type confusion is exercised here.
        assert await verifier.verify_token(_mint(private, aud=123)) is None
        assert (
            await verifier.verify_token(_mint(private, aud=[RESOURCE, 7]))
            is None
        )
        assert await verifier.verify_token("") is None
        assert await verifier.verify_token("not-a-jwt") is None
    finally:
        await verifier.aclose()


@pytest.mark.anyio
async def test_clock_skew_leeway_accepts_recent_and_rejects_beyond():
    private, material = _rsa_key()
    now = int(time.time())
    lenient = JwtTokenVerifier(
        ISSUER,
        RESOURCE,
        clock_skew=60,
        transport=_transport([material["jwk"]]),
    )
    strict = JwtTokenVerifier(
        ISSUER,
        RESOURCE,
        clock_skew=0,
        transport=_transport([material["jwk"]]),
    )
    try:
        assert (
            await lenient.verify_token(_mint(private, exp=now - 30))
            is not None
        )
        assert await lenient.verify_token(_mint(private, exp=now - 120)) is None
        assert (
            await lenient.verify_token(_mint(private, nbf=now + 30))
            is not None
        )
        assert await lenient.verify_token(_mint(private, nbf=now + 120)) is None
        assert await strict.verify_token(_mint(private, exp=now - 30)) is None
    finally:
        await lenient.aclose()
        await strict.aclose()


@pytest.mark.anyio
async def test_algorithm_allow_list_is_enforced_per_token():
    private, material = _rsa_key()
    verifier = JwtTokenVerifier(
        ISSUER,
        RESOURCE,
        algorithms=("RS256",),
        transport=_transport([material["jwk"]]),
    )
    try:
        assert await verifier.verify_token(_mint(private)) is not None
        assert (
            await verifier.verify_token(
                _mint(private, algorithm="RS384")
            )
            is None
        )
    finally:
        await verifier.aclose()


@pytest.mark.anyio
async def test_jwks_ignores_non_signing_symmetric_and_malformed_keys():
    private, material = _rsa_key("good")
    jwk = material["jwk"]
    entries = [
        jwk,
        {**jwk, "kid": "enc", "use": "enc"},
        {**jwk, "kid": "sign-only", "key_ops": ["sign"]},
        {**jwk, "kid": "hs-alg", "alg": "HS256"},
        {
            "kty": "oct",
            "kid": "oct",
            "k": base64.urlsafe_b64encode(b"shared-secret")
            .rstrip(b"=")
            .decode(),
            "use": "sig",
            "alg": "HS256",
        },
        {"kty": "RSA", "kid": "malformed"},
        {key: value for key, value in jwk.items() if key != "kid"},
    ]
    verifier = JwtTokenVerifier(
        ISSUER, RESOURCE, transport=_transport(entries)
    )
    try:
        assert (
            await verifier.verify_token(_mint(private, kid="good"))
            is not None
        )
        for kid in ("enc", "sign-only", "hs-alg", "oct", "malformed"):
            assert await verifier.verify_token(_mint(private, kid=kid)) is None
    finally:
        await verifier.aclose()


@pytest.mark.anyio
async def test_discovery_issuer_mismatch_and_insecure_jwks_uri_fail_closed():
    private, material = _rsa_key()

    def handler_for(payload: dict[str, Any]):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/.well-known/openid-configuration":
                return httpx.Response(200, json=payload)
            if request.url.path == "/jwks":
                return httpx.Response(200, json={"keys": [material["jwk"]]})
            return httpx.Response(404, json={})

        return handler

    mismatched = JwtTokenVerifier(
        ISSUER,
        RESOURCE,
        transport=httpx.MockTransport(
            handler_for({"issuer": "https://evil", "jwks_uri": JWKS_URL})
        ),
    )
    insecure = JwtTokenVerifier(
        ISSUER,
        RESOURCE,
        transport=httpx.MockTransport(
            handler_for(
                {
                    "issuer": ISSUER,
                    "jwks_uri": "http://idp.example.com/jwks",
                }
            )
        ),
    )
    redirected = JwtTokenVerifier(
        ISSUER,
        RESOURCE,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                302, headers={"Location": JWKS_URL}
            )
        ),
    )
    try:
        assert await mismatched.verify_token(_mint(private)) is None
        assert await insecure.verify_token(_mint(private)) is None
        assert await redirected.verify_token(_mint(private)) is None
    finally:
        await mismatched.aclose()
        await insecure.aclose()
        await redirected.aclose()


@pytest.mark.anyio
async def test_concurrent_unknown_kids_share_single_flight_refresh():
    private, material = _rsa_key()
    transport = _AsyncJWKSTransport([material["jwk"]], delay=0.02)
    clock = [1000.0]
    verifier = JwtTokenVerifier(
        ISSUER,
        RESOURCE,
        jwks_min_refresh_interval=30,
        jwks_negative_ttl=30,
        transport=transport,
        clock=lambda: clock[0],
    )
    try:
        assert await verifier.verify_token(_mint(private)) is not None
        assert transport.jwks_calls == 1

        # Move past the minimum refresh interval so exactly one caller may
        # refresh; all concurrent callers must share that single flight.
        clock[0] += 31
        tokens = [
            _mint(private, kid=f"random-{index}") for index in range(25)
        ]
        results = await asyncio.gather(
            *(verifier.verify_token(token) for token in tokens)
        )
        assert results == [None] * len(tokens)
        assert transport.jwks_calls == 2
        assert transport.max_in_flight == 1
    finally:
        await verifier.aclose()


@pytest.mark.anyio
async def test_negative_cache_is_bounded_under_many_random_kids():
    private, material = _rsa_key()
    calls: list[str] = []
    clock = [1000.0]
    verifier = JwtTokenVerifier(
        ISSUER,
        RESOURCE,
        jwks_min_refresh_interval=30,
        jwks_negative_ttl=30,
        negative_cache_max_entries=16,
        transport=_transport([material["jwk"]], calls=calls),
        clock=lambda: clock[0],
    )
    try:
        assert await verifier.verify_token(_mint(private)) is not None
        clock[0] += 31
        for index in range(200):
            assert (
                await verifier.verify_token(
                    _mint(private, kid=f"random-{index}")
                )
                is None
            )
        # One refresh after the interval, then the minimum interval and
        # negative cache suppress every remaining attacker-chosen kid.
        assert calls.count("/jwks") == 2
        assert len(verifier._negative) == 16
    finally:
        await verifier.aclose()


@pytest.mark.anyio
async def test_jwt_token_and_key_material_are_not_logged(caplog):
    caplog.set_level(logging.DEBUG)
    private, material = _rsa_key()
    token = _mint(private)
    verifier = JwtTokenVerifier(
        ISSUER, RESOURCE, transport=_transport([material["jwk"]])
    )
    try:
        assert await verifier.verify_token(token) is not None
        assert (
            await verifier.verify_token(_mint(private, kid="unknown"))
            is None
        )
    finally:
        await verifier.aclose()

    assert token not in caplog.text
    assert private.decode("utf-8") not in caplog.text
    assert "BEGIN PRIVATE KEY" not in caplog.text


def test_http_auth_config_repr_hides_secrets():
    from gramps_mcp.config import HttpAuthConfig

    config = HttpAuthConfig(
        token="static-secret",
        introspection_client_secret="introspection-secret",
    )
    rendered = repr(config)
    assert "static-secret" not in rendered
    assert "introspection-secret" not in rendered
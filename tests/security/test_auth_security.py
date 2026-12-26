"""Authentication and token-confusion security tests.

These tests consolidate the boundary between the three bearer verifiers
(static, introspection, JWT) and the WS1 identity resolver.  They are
hermetic and use only local keys and mock HTTP transports.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp.server.auth.provider import AccessToken

from gramps_mcp.abuse import principal_key
from gramps_mcp.config import HttpAuthConfig, IdentityConfig
from gramps_mcp.http_auth import (
    IntrospectionTokenVerifier,
    JwtTokenVerifier,
    StaticTokenVerifier,
)
from gramps_mcp.identity import (
    SERVICE_ISSUER,
    AuthenticationError,
    IdentityResolver,
    TenantId,
    TenantPaths,
    UserId,
    validate_identity_config,
)

ISSUER = "https://idp.example.com"
RESOURCE = "https://mcp.example.com"


def _rsa_material() -> tuple[bytes, dict[str, Any]]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update({"kid": "auth-security-1", "use": "sig", "alg": "RS256"})
    return private_pem, jwk


_PRIVATE_KEY, _JWK = _rsa_material()


def _mint(**overrides: Any) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "sub": "user-1",
        "aud": RESOURCE,
        "exp": now + 300,
        "iat": now,
        "scope": "gramps",
    }
    claims.update(overrides)
    return jwt.encode(
        claims,
        _PRIVATE_KEY,
        algorithm="RS256",
        headers={"kid": "auth-security-1"},
    )


def _resolver(mode: str = "per-user") -> IdentityResolver:
    return IdentityResolver(
        settings=SimpleNamespace(
            api_url="https://gramps.example.com",
            username="service-user",
            password="service-password",
            access_token=None,
            refresh_token=None,
            semantic_tree_id=None,
        ),
        identity=IdentityConfig(mode=mode),
        pool=SimpleNamespace(),
    )


def _access_token(
    *, subject: str | None, claims: dict[str, Any]
) -> AccessToken:
    return AccessToken(
        token="presented-token",
        client_id="client",
        scopes=[],
        subject=subject,
        claims=claims,
    )


@pytest.mark.anyio
async def test_static_token_is_exact_and_subjectless() -> None:
    verifier = StaticTokenVerifier("static-secret")
    assert await verifier.verify_token("") is None
    assert await verifier.verify_token("static-secret ") is None
    assert await verifier.verify_token("static-secret-extra") is None
    assert await verifier.verify_token("Static-secret") is None

    token = await verifier.verify_token("static-secret")
    assert token is not None
    assert token.subject is None
    assert token.claims == {"auth_method": "static"}


@pytest.mark.parametrize(
    "auth_config",
    [
        HttpAuthConfig(
            token="static-secret",
            introspection_url="https://idp.example.com/introspect",
            require_subject=True,
        ),
        HttpAuthConfig(
            token="static-secret",
            jwt_enabled=True,
            issuer_url=ISSUER,
            resource_url=RESOURCE,
        ),
    ],
)
def test_static_token_cannot_be_used_in_per_user_mode(
    auth_config: HttpAuthConfig,
) -> None:
    with pytest.raises(ValueError, match="static bearer"):
        validate_identity_config(
            IdentityConfig(mode="per-user"),
            auth_config,
            transport="streamable-http",
        )


@pytest.mark.anyio
async def test_jwt_auth_method_claim_cannot_select_another_verifier() -> None:
    verifier = JwtTokenVerifier(
        ISSUER,
        RESOURCE,
        jwks_url=f"{ISSUER}/jwks",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"keys": [_JWK]})
        ),
    )
    try:
        token = await verifier.verify_token(
            _mint(auth_method="static", sub="user-1")
        )
    finally:
        await verifier.aclose()

    assert token is not None
    assert token.claims is not None
    assert token.claims["auth_method"] == "jwt"
    principal = _resolver()._principal_from_token(token)
    assert principal.user_id == UserId(ISSUER, "user-1")
    assert principal.auth_method == "jwt"


@pytest.mark.anyio
async def test_introspection_auth_method_is_fixed_and_subject_is_required() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "active": True,
                "iss": ISSUER,
                "aud": RESOURCE,
                "auth_method": "jwt",
            },
        )

    verifier = IntrospectionTokenVerifier(
        f"{ISSUER}/introspect",
        auth_method="none",
        transport=httpx.MockTransport(handler),
    )
    try:
        subjectless = await verifier.verify_token("opaque-token")
    finally:
        await verifier.aclose()

    assert subjectless is not None
    assert subjectless.subject is None
    assert subjectless.claims is not None
    assert subjectless.claims["auth_method"] == "introspection"
    with pytest.raises(AuthenticationError):
        _resolver()._principal_from_token(subjectless)

    def with_subject(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "active": True,
                "iss": ISSUER,
                "aud": RESOURCE,
                "sub": "alice",
                "auth_method": "jwt",
            },
        )

    verifier = IntrospectionTokenVerifier(
        f"{ISSUER}/introspect",
        auth_method="none",
        transport=httpx.MockTransport(with_subject),
    )
    try:
        token = await verifier.verify_token("opaque-token")
    finally:
        await verifier.aclose()
    assert token is not None
    principal = _resolver()._principal_from_token(token)
    assert principal.user_id == UserId(ISSUER, "alice")
    assert principal.auth_method == "introspection"


@pytest.mark.anyio
async def test_verifier_subject_is_authoritative_over_claims() -> None:
    resolver = _resolver()
    with_verifier_subject = _access_token(
        subject="alice",
        claims={
            "iss": ISSUER,
            "sub": "bob",
            "auth_method": "introspection",
        },
    )
    assert (
        resolver._principal_from_token(with_verifier_subject).user_id
        == UserId(ISSUER, "alice")
    )

    with_claim_subject = _access_token(
        subject=None,
        claims={
            "iss": ISSUER,
            "sub": "bob",
            "auth_method": "introspection",
        },
    )
    assert (
        resolver._principal_from_token(with_claim_subject).user_id
        == UserId(ISSUER, "bob")
    )


def test_per_user_rejects_static_method_even_with_a_subject() -> None:
    resolver = _resolver()
    token = _access_token(
        subject="static:client",
        claims={
            "iss": ISSUER,
            "sub": "static:client",
            "auth_method": "static",
        },
    )
    with pytest.raises(AuthenticationError):
        resolver._principal_from_token(token)


def test_service_mode_uses_explicit_service_principal() -> None:
    resolver = _resolver("service")
    subjectless = _access_token(
        subject=None, claims={"auth_method": "static"}
    )
    principal = resolver._principal_from_token(subjectless)
    assert principal.service is True
    assert principal.user_id == UserId(SERVICE_ISSUER, "service:local")
    assert principal.audit_actor == "service:local"

    with_subject = _access_token(
        subject="alice",
        claims={
            "iss": ISSUER,
            "sub": "alice",
            "auth_method": "static",
        },
    )
    stable = resolver._principal_from_token(with_subject)
    assert stable.service is True
    assert stable.user_id == UserId(ISSUER, "alice")
    assert stable.audit_actor == "alice"

def test_same_subject_on_different_issuers_is_distinct() -> None:
    """A subject is only unique within its issuer (no cross-IdP collapse)."""

    resolver = _resolver()

    def principal_for(issuer: str) -> Any:
        return resolver._principal_from_token(
            _access_token(
                subject="alice",
                claims={
                    "iss": issuer,
                    "sub": "alice",
                    "auth_method": "jwt",
                },
            )
        )

    first = principal_for("https://idp-one.example.com")
    second = principal_for("https://idp-two.example.com")
    assert first.user_id == UserId("https://idp-one.example.com", "alice")
    assert second.user_id == UserId("https://idp-two.example.com", "alice")
    assert first.user_id != second.user_id


@pytest.mark.parametrize("method", ["", "unknown", "ldap", "static"])
def test_per_user_rejects_non_subject_auth_methods(method: str) -> None:
    """A caller-supplied method/subject cannot select a weaker identity path."""

    resolver = _resolver()
    token = _access_token(
        subject="alice",
        claims={"iss": ISSUER, "sub": "alice", "auth_method": method},
    )
    with pytest.raises(AuthenticationError):
        resolver._principal_from_token(token)


def test_missing_issuer_cannot_form_a_stable_identity() -> None:
    """An issuer-less token must not collapse into a shared subject key."""

    token = _access_token(
        subject="alice",
        claims={"sub": "alice", "auth_method": "introspection"},
    )
    with pytest.raises(AuthenticationError):
        _resolver()._principal_from_token(token)

    # In service mode the same token is explicitly subjectless and uses the
    # configured service principal rather than an issuer-less user identity.
    service = _resolver("service")._principal_from_token(token)
    assert service.user_id == UserId(SERVICE_ISSUER, "service:local")
    assert service.service is True


def test_service_mode_stable_subjects_have_distinct_state_and_quota_keys() -> None:
    """Service callers share Gramps credentials, not private state/quotas.

    Subjectless service callers share the configured service principal. A
    stable ``(issuer, subject)`` keeps the service Gramps credential but
    selects a distinct ``principal.user_id``, which changes tenant paths,
    notification scope, and the principal limiter key.
    """

    resolver = _resolver("service")
    tenant = TenantId("https://gramps.example.com", "tree1")

    def principal_for(subject: str | None, method: str):
        return resolver._principal_from_token(
            _access_token(
                subject=subject,
                claims={
                    "iss": ISSUER,
                    "sub": subject,
                    "auth_method": method,
                },
            )
        )

    alice = principal_for("alice", "introspection")
    bob = principal_for("bob", "introspection")
    subjectless = principal_for(None, "static")

    assert alice.service is True and bob.service is True
    assert alice.user_id == UserId(ISSUER, "alice")
    assert bob.user_id == UserId(ISSUER, "bob")
    assert alice.user_id != bob.user_id
    assert subjectless.user_id == UserId(SERVICE_ISSUER, "service:local")
    assert subjectless.audit_actor == "service:local"

    base = Path("/tmp/ws6-service-mode")
    alice_paths = TenantPaths.for_scope(base, tenant, alice.user_id)
    bob_paths = TenantPaths.for_scope(base, tenant, bob.user_id)
    service_paths = TenantPaths.for_scope(
        base, tenant, subjectless.user_id
    )
    assert len({alice_paths.root, bob_paths.root, service_paths.root}) == 3

    alice_key = principal_key(tenant, alice.user_id)
    bob_key = principal_key(tenant, bob.user_id)
    service_key = principal_key(tenant, subjectless.user_id)
    assert alice_key != bob_key
    assert alice_key != service_key
    assert service_key == (
        "https://gramps.example.com",
        "tree1",
        SERVICE_ISSUER,
        "service:local",
    )

    # The Gramps credential is still the one explicit service account.
    service_credentials = resolver._service_credentials()
    assert service_credentials.username == "service-user"
    assert service_credentials.password == "service-password"

"""Property tests for authentication/tenant parsing boundaries.

These tests exercise the pure, security-sensitive parsing helpers that sit
between untrusted HTTP claims and tenant identity.  They are hermetic: no
network, IdP, or Gramps service is used.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import anyio
import httpx
import pytest
from hypothesis import assume, example, given, settings
from hypothesis import strategies as st
from mcp.server.auth.provider import AccessToken

from gramps_mcp.config import IdentityConfig
from gramps_mcp.http_auth import JwtTokenVerifier, _normalize_jwt_audience
from gramps_mcp.identity import (
    AuthenticationError,
    IdentityResolver,
    TenantId,
    TenantPaths,
    UserId,
    _safe_claims,
    _safe_segment,
    api_instance_segment,
)

_PRINTABLE = st.characters(min_codepoint=0x20, max_codepoint=0x7E)
_TEXT = st.text(max_size=400)
_ISSUER = "https://idp.example.com"


def _resolver(mode: str = "per-user") -> IdentityResolver:
    return IdentityResolver(
        settings=SimpleNamespace(),
        identity=IdentityConfig(mode=mode),
        pool=SimpleNamespace(),
    )


def _access_token(
    *,
    subject: str | None,
    claims: dict[str, Any],
) -> AccessToken:
    return AccessToken(
        token="token-value",
        client_id="client",
        scopes=[],
        subject=subject,
        claims=claims,
    )


@settings(max_examples=100)
@given(value=_TEXT)
def test_safe_segment_is_a_single_safe_path_component(value: str) -> None:
    try:
        segment = _safe_segment(value, label="tree_id")
    except ValueError:
        assert not value.strip()
        return

    assert segment not in {".", ".."}
    assert "/" not in segment
    assert "\\" not in segment
    assert "\x00" not in segment
    assert len(segment) <= 128
    if segment == value.strip():
        assert segment
    else:
        assert segment.startswith("h-")
        assert len(segment) == 18
        int(segment[2:], 16)


@settings(max_examples=100)
@given(
    tree=st.text(alphabet=_PRINTABLE, min_size=1, max_size=200).map(
        lambda value: f"tree-{value}"
    ),
    subject=st.text(alphabet=_PRINTABLE, min_size=1, max_size=500).map(
        lambda value: f"subject-{value}"
    ),
    issuer=st.text(alphabet=_PRINTABLE, min_size=1, max_size=500).map(
        lambda value: f"issuer-{value}"
    ),
)
def test_tenant_paths_stay_under_base_and_never_embed_user(
    tree: str, subject: str, issuer: str
) -> None:
    assume(tree.strip() and subject.strip() and issuer.strip())
    tenant = TenantId("https://gramps.example.com", tree)
    user = UserId(issuer, subject)
    base = Path("/tmp/ws6-tenant-property")

    paths = TenantPaths.for_scope(base, tenant, user)

    assert paths.root.is_relative_to(base)
    assert paths.root.parts[-3] == api_instance_segment(tenant.api_instance)
    assert user.subject not in paths.root.parts
    assert user.issuer not in paths.root.parts
    for name in (
        "data_dir",
        "state_dir",
        "journal_dir",
        "review_dir",
        "diff_dir",
        "semantic_index_path",
        "monitor_db_path",
        "temp_dir",
        "download_dir",
    ):
        value = getattr(paths, name)
        assert value is not None
        assert value.is_relative_to(paths.root)


@settings(max_examples=100)
@given(
    parts=st.lists(
        st.text(alphabet=_PRINTABLE, min_size=0, max_size=24), max_size=4
    )
)
def test_tenant_path_resolution_never_escapes_root(parts: list[str]) -> None:
    tenant = TenantId("https://gramps.example.com", "tree1")
    user = UserId(_ISSUER, "alice")
    paths = TenantPaths.for_scope(Path("/tmp/ws6-path-property"), tenant, user)

    try:
        resolved = paths.path(*parts)
    except ValueError:
        return
    assert resolved.is_relative_to(paths.root.resolve())


@settings(max_examples=100)
@given(value=_TEXT)
def test_api_instance_segment_is_fixed_width_hex(value: str) -> None:
    segment = api_instance_segment(value)
    assert len(segment) == 16
    int(segment, 16)
    assert segment == api_instance_segment(value)


def test_api_instance_segment_normalizes_url_variants() -> None:
    assert api_instance_segment(" HTTPS://Example.COM:443/ ") == (
        api_instance_segment("https://example.com")
    )
    assert api_instance_segment("http://example.com:80/api/") == (
        api_instance_segment("http://example.com/api")
    )


@settings(max_examples=100)
@given(
    subject=st.one_of(
        st.none(),
        st.integers(),
        st.floats(allow_nan=False, allow_infinity=False),
        st.booleans(),
        st.binary(),
        st.text(alphabet=_PRINTABLE, min_size=0, max_size=20),
    )
)
@example(subject="")
@example(subject="   ")
def test_per_user_rejects_non_string_or_blank_claim_subject(
    subject: object,
) -> None:
    resolver = _resolver()
    token = _access_token(
        subject=None,
        claims={
            "iss": _ISSUER,
            "sub": subject,
            "auth_method": "introspection",
        },
    )
    if isinstance(subject, str) and subject.strip():
        principal = resolver._principal_from_token(token)
        assert principal.user_id == UserId(_ISSUER, subject)
        return
    with pytest.raises(AuthenticationError):
        resolver._principal_from_token(token)


@settings(max_examples=100)
@given(subject=st.text(min_size=513, max_size=600))
def test_per_user_rejects_oversized_subject(subject: str) -> None:
    resolver = _resolver()
    token = _access_token(
        subject=subject,
        claims={
            "iss": _ISSUER,
            "sub": subject,
            "auth_method": "jwt",
        },
    )
    with pytest.raises((AuthenticationError, ValueError)):
        resolver._principal_from_token(token)


@settings(max_examples=100)
@given(
    first=st.text(alphabet=_PRINTABLE, min_size=1, max_size=64),
    second=st.text(alphabet=_PRINTABLE, min_size=1, max_size=64),
)
def test_distinct_subjects_map_to_distinct_principals(
    first: str, second: str
) -> None:
    assume(first.strip() and second.strip())
    assume(first.strip() != second.strip())
    resolver = _resolver()

    def principal_for(subject: str):
        return resolver._principal_from_token(
            _access_token(
                subject=subject,
                claims={
                    "iss": _ISSUER,
                    "sub": subject,
                    "auth_method": "jwt",
                },
            )
        )

    assert principal_for(first).user_id != principal_for(second).user_id


@settings(max_examples=100)
@given(value=st.text(max_size=400))
def test_jwt_audience_normalization_rejects_unsafe_components(
    value: str,
) -> None:
    normalized = _normalize_jwt_audience(value)
    if normalized is None:
        return
    assert "#" not in normalized
    parsed = urlsplit(normalized)
    if parsed.scheme and parsed.netloc:
        assert parsed.username is None
        assert parsed.password is None
        assert parsed.fragment == ""
        assert not (
            "?" in value and not parsed.query
        ), "empty query delimiter must be rejected"


@settings(max_examples=100)
@given(
    claims=st.dictionaries(
        st.text(max_size=20),
        st.one_of(
            st.none(),
            st.booleans(),
            st.integers(),
            st.floats(allow_nan=False, allow_infinity=False),
            st.text(max_size=40),
            st.lists(
                st.one_of(
                    st.none(),
                    st.booleans(),
                    st.integers(),
                    st.text(max_size=20),
                ),
                max_size=5,
            ),
        ),
        max_size=10,
    )
)
def test_scope_parsing_only_returns_strings(claims: dict[str, Any]) -> None:
    scopes = JwtTokenVerifier._scopes_for(claims)
    assert isinstance(scopes, list)
    assert all(isinstance(item, str) for item in scopes)


@settings(max_examples=100)
@given(
    claims=st.dictionaries(
        st.text(max_size=20),
        st.recursive(
            st.one_of(
                st.none(),
                st.booleans(),
                st.integers(),
                st.floats(allow_nan=False, allow_infinity=False),
                st.text(max_size=30),
            ),
            lambda child: st.one_of(
                st.lists(child, max_size=4),
                st.dictionaries(st.text(max_size=10), child, max_size=4),
            ),
            max_leaves=8,
        ),
        max_size=10,
    )
)
def test_safe_claims_drops_untrusted_nested_values(
    claims: dict[str, Any],
) -> None:
    safe = _safe_claims(claims)
    assert set(safe) <= {
        "iss",
        "sub",
        "aud",
        "scope",
        "scp",
        "client_id",
        "azp",
        "auth_method",
        "exp",
        "iat",
        "nbf",
    }
    for value in safe.values():
        assert (
            value is None
            or isinstance(value, (str, int, float, bool))
            or isinstance(value, list)
        )
        if isinstance(value, list):
            assert all(
                isinstance(item, (str, int, float, bool)) for item in value
            )


@settings(max_examples=50)
@given(token=st.text(max_size=300))
def test_jwt_verification_is_total_for_arbitrary_tokens(token: str) -> None:
    verifier = JwtTokenVerifier(
        _ISSUER,
        "https://mcp.example.com",
        jwks_url=f"{_ISSUER}/jwks",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"keys": []})
        ),
    )

    async def run() -> None:
        try:
            assert await verifier.verify_token(token) is None
        finally:
            await verifier.aclose()

    anyio.run(run)


@settings(max_examples=100)
@given(value=_TEXT)
def test_safe_segment_is_idempotent(value: str) -> None:
    try:
        first = _safe_segment(value, label="tree_id")
    except ValueError:
        return
    assert _safe_segment(first, label="tree_id") == first


@settings(max_examples=100)
@given(
    issuer_one=st.text(alphabet=_PRINTABLE, min_size=1, max_size=80),
    issuer_two=st.text(alphabet=_PRINTABLE, min_size=1, max_size=80),
    subject=st.text(alphabet=_PRINTABLE, min_size=1, max_size=80),
)
def test_same_subject_on_distinct_issuers_is_distinct(
    issuer_one: str, issuer_two: str, subject: str
) -> None:
    assume(issuer_one.strip() and issuer_two.strip() and subject.strip())
    assume(issuer_one.strip() != issuer_two.strip())
    resolver = _resolver()

    def principal_for(issuer: str) -> Any:
        return resolver._principal_from_token(
            _access_token(
                subject=subject,
                claims={
                    "iss": issuer,
                    "sub": subject,
                    "auth_method": "jwt",
                },
            )
        )

    assert principal_for(issuer_one).user_id != principal_for(issuer_two).user_id
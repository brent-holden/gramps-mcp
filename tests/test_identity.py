from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.server.auth.provider import AccessToken
from mcp.shared.exceptions import MCPError

from gramps_mcp import shared
from gramps_mcp.config import HttpAuthConfig, IdentityConfig, Settings
from gramps_mcp.identity import (
    SERVICE_ISSUER,
    AuthenticationError,
    ClientPool,
    CredentialRecord,
    CredentialWriteBackError,
    IdentityMiddleware,
    IdentityResolutionError,
    IdentityResolver,
    MissingResolvedContextError,
    PoolKey,
    ResolvedContext,
    StaleCredentialVersionError,
    TenantContext,
    TenantId,
    TenantPaths,
    TokenUpdate,
    UserId,
    current_resolved_context,
    local_principal,
    normalize_api_instance,
    resolved_context_scope,
    validate_identity_config,
)


class FakeClient:
    def __init__(self, label: str = "client") -> None:
        self.label = label
        self.closed = 0

    async def aclose(self) -> None:
        self.closed += 1


class FakeProvider:
    def __init__(self, *records: CredentialRecord) -> None:
        self.records = {
            (record.issuer, record.subject, record.api_instance): record
            for record in records
        }

    async def load(
        self,
        *,
        issuer: str,
        subject: str,
        api_instance: str,
    ) -> CredentialRecord | None:
        return self.records.get((issuer, subject, api_instance))


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "api_url": "https://gramps.example.com",
        "username": "service-user",
        "password": "service-password",
        "data_dir": tmp_path / "data",
        "journal_dir": tmp_path / "state" / "journal",
        "review_dir": tmp_path / "state" / "reviews",
        "diff_dir": tmp_path / "state" / "diffs",
        "semantic_index_path": tmp_path / "data" / "semantic.sqlite3",
        "monitor_db_path": tmp_path / "data" / "monitor.sqlite3",
    }
    values.update(overrides)
    return Settings(**values)


def make_token(
    *,
    subject: Any = "alice",
    issuer: Any = "https://idp.example.com",
    method: str = "introspection",
    token: str = "secret-token",
) -> AccessToken:
    claims: dict[str, Any] = {"auth_method": method}
    if issuer is not ...:
        claims["iss"] = issuer
    if subject is not ...:
        claims["sub"] = subject
    return AccessToken(
        token=token,
        client_id="test-client",
        scopes=["gramps"],
        subject=subject if isinstance(subject, str) else None,
        claims=claims,
    )


def make_resolver(
    settings: Settings,
    identity: IdentityConfig,
    provider: FakeProvider | None,
    *,
    tree_id: str = "tree-1",
) -> tuple[IdentityResolver, list[tuple[Settings, CredentialRecord, FakeClient]]]:
    created: list[tuple[Settings, CredentialRecord, FakeClient]] = []

    def factory(
        user_settings: Settings, credentials: CredentialRecord
    ) -> FakeClient:
        client = FakeClient(f"client-{len(created)}")
        created.append((user_settings, credentials, client))
        return client

    async def tree_resolver(_client: Any, _settings: Settings) -> str:
        return tree_id

    resolver = IdentityResolver(
        settings=settings,
        identity=identity,
        pool=ClientPool(max_clients=8),
        credential_provider=provider,
        client_factory=factory,
        tree_resolver=tree_resolver,
    )
    return resolver, created


def test_normalize_api_instance_is_stable() -> None:
    assert (
        normalize_api_instance("HTTPS://Example.COM:443/gramps/")
        == "https://example.com/gramps"
    )
    assert normalize_api_instance("http://example.com:80") == "http://example.com"
    assert (
        normalize_api_instance("http://example.com:8080/")
        == "http://example.com:8080"
    )


@pytest.mark.anyio
async def test_tenant_identity_and_paths_survive_token_rotation(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    identity = IdentityConfig(mode="per-user")
    provider = FakeProvider(
        CredentialRecord(
            issuer="https://idp.example.com",
            subject="alice",
            api_instance="https://gramps.example.com",
            username="alice",
            password="pw",
            version=1,
        )
    )
    resolver, created = make_resolver(settings, identity, provider)

    first = await resolver.resolve(
        make_token(token="token-one"), use_auth_context=False
    )
    created_after_first = len(created)
    second = await resolver.resolve(
        make_token(token="token-two"), use_auth_context=False
    )

    assert first.tenant_id == second.tenant_id
    assert first.paths == second.paths
    assert first.client is second.client
    # Rotation of the MCP bearer token creates no new Gramps client.
    assert len(created) == created_after_first
    assert "alice" not in str(first.paths.root)
    assert "token-one" not in str(first.paths.root)
    assert "token-two" not in str(first.paths.root)


@pytest.mark.anyio
async def test_per_user_rejects_static_and_subjectless_tokens(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    identity = IdentityConfig(mode="per-user")
    resolver, created = make_resolver(settings, identity, FakeProvider())

    static = AccessToken(
        token="static-secret",
        client_id="static",
        scopes=["gramps"],
        claims={"auth_method": "static"},
    )
    with pytest.raises(AuthenticationError):
        await resolver.resolve(static, use_auth_context=False)

    for token in (
        make_token(subject=None),
        make_token(subject=""),
        make_token(subject="   "),
        make_token(subject=123),
        make_token(subject="alice", issuer=None),
        make_token(subject="alice", issuer=""),
    ):
        with pytest.raises(AuthenticationError):
            await resolver.resolve(token, use_auth_context=False)

    assert created == []


@pytest.mark.anyio
async def test_two_users_on_one_tree_get_distinct_clients_and_paths(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    identity = IdentityConfig(mode="per-user")
    provider = FakeProvider(
        CredentialRecord(
            issuer="https://idp.example.com",
            subject="alice",
            api_instance="https://gramps.example.com",
            username="alice",
            password="pw",
        ),
        CredentialRecord(
            issuer="https://idp.example.com",
            subject="bob",
            api_instance="https://gramps.example.com",
            username="bob",
            password="pw",
        ),
    )
    resolver, _created = make_resolver(settings, identity, provider)

    alice = await resolver.resolve(
        make_token(subject="alice"), use_auth_context=False
    )
    bob = await resolver.resolve(
        make_token(subject="bob"), use_auth_context=False
    )

    assert alice.tenant_id == bob.tenant_id
    assert alice.paths.root != bob.paths.root
    assert alice.client is not bob.client
    assert alice.user_id != bob.user_id


@pytest.mark.anyio
async def test_service_mode_uses_service_principal_and_never_user_fallback(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    identity = IdentityConfig(
        mode="service", service_principal="service:indexer"
    )
    resolver, created = make_resolver(settings, identity, FakeProvider())

    service = await resolver.resolve(None, use_auth_context=False)
    assert service.principal.service_principal == "service:indexer"
    assert service.principal.user_id == UserId(
        SERVICE_ISSUER, "service:indexer"
    )
    assert service.principal.audit_actor == "service:indexer"
    assert service.tenant.identity_mode == "service"
    assert created and created[0][1].username == "service-user"

    identified = await resolver.resolve(
        make_token(subject="alice"), use_auth_context=False
    )
    assert identified.principal.user_id == UserId(
        "https://idp.example.com", "alice"
    )
    assert identified.principal.audit_actor == "alice"
    assert identified.principal.service is True


@pytest.mark.anyio
async def test_per_user_missing_record_does_not_use_service_credentials(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    identity = IdentityConfig(mode="per-user")
    resolver, created = make_resolver(settings, identity, FakeProvider())

    with pytest.raises(IdentityResolutionError):
        await resolver.resolve(
            make_token(subject="alice"), use_auth_context=False
        )
    assert created == []


@pytest.mark.anyio
async def test_credential_tree_binding_mismatch_fails_closed(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    identity = IdentityConfig(mode="per-user")
    provider = FakeProvider(
        CredentialRecord(
            issuer="https://idp.example.com",
            subject="alice",
            api_instance="https://gramps.example.com",
            username="alice",
            password="pw",
            tree_id="tree-a",
        )
    )
    resolver, _created = make_resolver(
        settings, identity, provider, tree_id="tree-b"
    )

    with pytest.raises(IdentityResolutionError):
        await resolver.resolve(
            make_token(subject="alice"), use_auth_context=False
        )


def test_validate_identity_config_rejects_unsafe_modes() -> None:
    local = IdentityConfig(mode="local")
    assert validate_identity_config(local, HttpAuthConfig()) is local

    with pytest.raises(ValueError):
        validate_identity_config(
            IdentityConfig(mode="per-user"),
            HttpAuthConfig(token="static"),
            transport="streamable-http",
        )
    with pytest.raises(ValueError):
        validate_identity_config(
            IdentityConfig(mode="per-user"),
            HttpAuthConfig(
                introspection_url="https://idp.example.com/introspect",
                require_subject=True,
            ),
            transport="stdio",
        )
    with pytest.raises(ValueError):
        validate_identity_config(
            IdentityConfig(mode="per-user"),
            HttpAuthConfig(
                token="static",
                introspection_url="https://idp.example.com/introspect",
                require_subject=True,
            ),
            transport="streamable-http",
        )
    with pytest.raises(ValueError):
        validate_identity_config(
            IdentityConfig(mode="per-user"),
            HttpAuthConfig(
                introspection_url="https://idp.example.com/introspect",
                require_subject=False,
            ),
            transport="streamable-http",
        )

    introspection = HttpAuthConfig(
        introspection_url="https://idp.example.com/introspect",
        require_subject=True,
    )
    assert (
        validate_identity_config(
            IdentityConfig(mode="per-user"),
            introspection,
            transport="streamable-http",
        ).mode
        == "per-user"
    )

    # WS3 will add the concrete JWT verifier; validation must already accept a
    # subject-enforcing JWT configuration without a static verifier.
    jwt_config = SimpleNamespace(
        enabled=True,
        token=None,
        introspection_url=None,
        require_subject=False,
        jwt_enabled=True,
        jwt_require_subject=True,
    )
    assert (
        validate_identity_config(
            IdentityConfig(mode="per-user"),
            jwt_config,  # type: ignore[arg-type]
            transport="streamable-http",
        ).mode
        == "per-user"
    )

    with pytest.raises(ValueError):
        validate_identity_config(
            IdentityConfig(mode="service"),
            HttpAuthConfig(token="static"),
            service_credentials_available=False,
        )
    assert (
        validate_identity_config(
            IdentityConfig(mode="service"),
            HttpAuthConfig(token="static"),
            service_credentials_available=True,
        ).mode
        == "service"
    )


@pytest.mark.anyio
async def test_client_pool_bounds_eviction_and_async_close() -> None:
    clock = [0.0]
    pool = ClientPool(
        max_clients=2, idle_ttl=10.0, clock=lambda: clock[0]
    )
    tenant = TenantId("https://gramps.example.com", "tree-1")
    alice = UserId("https://idp.example.com", "alice")
    bob = UserId("https://idp.example.com", "bob")
    carol = UserId("https://idp.example.com", "carol")
    a, b, c = FakeClient("a"), FakeClient("b"), FakeClient("c")

    a_checkout = await pool.get(PoolKey(tenant, alice, 1), lambda: a)
    assert a_checkout.client is a
    await pool.release(a_checkout)
    clock[0] = 1.0
    a_checkout = await pool.get(PoolKey(tenant, alice, 1), lambda: a)
    assert a_checkout.client is a
    await pool.release(a_checkout)
    clock[0] = 2.0
    b_checkout = await pool.get(PoolKey(tenant, bob, 1), lambda: b)
    assert b_checkout.client is b
    await pool.release(b_checkout)
    clock[0] = 3.0
    c_checkout = await pool.get(PoolKey(tenant, carol, 1), lambda: c)
    assert c_checkout.client is c

    assert a.closed == 1  # least-recently-used idle entry was evicted
    assert b.closed == 0
    assert c.closed == 0
    assert len(pool) == 2

    await pool.release(c_checkout)
    await pool.aclose()
    assert b.closed == 1
    assert c.closed == 1
    assert len(pool) == 0


@pytest.mark.anyio
async def test_client_pool_idle_reap_and_version_invalidation() -> None:
    clock = [0.0]
    pool = ClientPool(
        max_clients=8, idle_ttl=5.0, clock=lambda: clock[0]
    )
    tenant = TenantId("https://gramps.example.com", "tree-1")
    alice = UserId("https://idp.example.com", "alice")
    first = FakeClient("first")
    first_checkout = await pool.get(
        PoolKey(tenant, alice, 1), lambda: first
    )
    await pool.release(first_checkout)

    clock[0] = 6.0
    await pool.reap_idle()
    assert first.closed == 1
    assert len(pool) == 0

    second = FakeClient("second")
    second_checkout = await pool.get(
        PoolKey(tenant, alice, 1), lambda: second
    )
    await pool.release(second_checkout)
    await pool.evict_credential_version(alice, 2)
    assert second.closed == 1

    third = FakeClient("third")
    third_checkout = await pool.get(
        PoolKey(tenant, alice, 2), lambda: third
    )
    await pool.release(third_checkout)

    async def sink(_update: TokenUpdate) -> int:
        return 3

    new_version = await pool.write_back_tokens(
        user_id=alice,
        credential_version=2,
        update=TokenUpdate(access_token="new-access"),
        sink=sink,
    )
    assert new_version == 3
    assert third.closed == 1

    async def failing_sink(_update: TokenUpdate) -> int:
        raise RuntimeError("write failed")

    with pytest.raises(CredentialWriteBackError):
        await pool.write_back_tokens(
            user_id=alice,
            credential_version=3,
            update=TokenUpdate(access_token="new-access"),
            sink=failing_sink,
        )
    await pool.aclose()


@pytest.mark.anyio
async def test_promote_at_max_clients_one_keeps_returned_client() -> None:
    pool = ClientPool(max_clients=1)
    tenant_id = TenantId("https://gramps.example.com", "tree-1")
    user_id = UserId("https://idp.example.com", "alice")
    bootstrap_key = PoolKey(None, user_id, 1)
    tenant_key = PoolKey(tenant_id, user_id, 1)
    bootstrap = FakeClient("bootstrap")

    bootstrap_checkout = await pool.get(
        bootstrap_key, lambda: bootstrap
    )
    assert bootstrap_checkout.client is bootstrap
    client = await pool.promote(bootstrap_checkout, tenant_key)

    assert client.client is bootstrap
    assert bootstrap.closed == 0
    assert len(pool) == 1
    assert pool.keys() == (tenant_key,)

    await pool.release(client)
    await pool.aclose()
    assert bootstrap.closed == 1


@pytest.mark.anyio
async def test_promote_moves_only_the_named_source_checkout() -> None:
    pool = ClientPool(max_clients=8)
    tenant_id = TenantId("https://gramps.example.com", "tree-1")
    user_id = UserId("https://idp.example.com", "alice")
    source_key = PoolKey(None, user_id, 1)
    target_key = PoolKey(tenant_id, user_id, 1)
    source_client = FakeClient("source")
    target_client = FakeClient("target")

    # Two in-flight checkouts of the bootstrap client.
    source_first = await pool.get(source_key, lambda: source_client)
    source_second = await pool.get(source_key, lambda: source_client)
    target_checkout = await pool.get(target_key, lambda: target_client)
    assert source_first.client is source_client
    assert source_second.client is source_client
    assert target_checkout.client is target_client

    result = await pool.promote(source_first, target_key)
    assert result.client is target_client
    assert source_client.closed == 0  # one checkout is still active
    assert target_client.closed == 0

    await pool.release(source_second)
    # The source entry remains a valid idle resident for future checkouts;
    # it is not retired just because one of its checkouts moved.
    assert source_client.closed == 0

    await pool.release(target_checkout)
    await pool.release(result)
    await pool.aclose()
    assert source_client.closed == 1
    assert target_client.closed == 1


@pytest.mark.anyio
async def test_promote_twice_does_not_invent_extra_lease() -> None:
    clock = [0.0]
    pool = ClientPool(
        max_clients=8, idle_ttl=5.0, clock=lambda: clock[0]
    )
    tenant_id = TenantId("https://gramps.example.com", "tree-1")
    user_id = UserId("https://idp.example.com", "alice")
    source_key = PoolKey(None, user_id, 1)
    target_key = PoolKey(tenant_id, user_id, 1)
    client = FakeClient("client")

    first = await pool.get(source_key, lambda: client)
    second = await pool.get(source_key, lambda: client)
    first_promoted = await pool.promote(first, target_key)
    second_promoted = await pool.promote(second, target_key)
    assert first_promoted.client is client
    assert second_promoted.client is client

    assert pool._entries[target_key].leases == 2
    await pool.release(first_promoted)
    await pool.release(second_promoted)
    assert pool._entries[target_key].leases == 0

    clock[0] = 6.0
    await pool.reap_idle()
    assert client.closed == 1
    await pool.aclose()


@pytest.mark.anyio
async def test_promote_transfers_retired_source_lease() -> None:
    pool = ClientPool(max_clients=8)
    tenant_id = TenantId("https://gramps.example.com", "tree-1")
    user_id = UserId("https://idp.example.com", "alice")
    source_key = PoolKey(None, user_id, 1)
    target_key = PoolKey(tenant_id, user_id, 1)
    source_client = FakeClient("source")
    target_client = FakeClient("target")

    source_first = await pool.get(source_key, lambda: source_client)
    source_second = await pool.get(source_key, lambda: source_client)
    target_checkout = await pool.get(target_key, lambda: target_client)
    assert source_first.client is source_client
    assert source_second.client is source_client
    assert target_checkout.client is target_client

    first = await pool.promote(source_first, target_key)
    assert source_client.closed == 0  # one checkout remains on the source
    second = await pool.promote(source_second, target_key)
    assert first.client is target_client
    assert second.client is target_client
    assert source_client.closed == 1  # source closes on its last release
    assert pool._entries[target_key].leases == 3

    await pool.release(target_checkout)
    await pool.release(first)
    await pool.release(second)
    assert pool._entries[target_key].leases == 0
    await pool.aclose()
    assert target_client.closed == 1


@pytest.mark.anyio
async def test_promote_older_checkout_does_not_close_newer_generation() -> None:
    """Review interleaving A: a newer bootstrap generation is not the caller's."""

    pool = ClientPool(max_clients=8)
    tenant_id = TenantId("https://gramps.example.com", "tree-1")
    user_id = UserId("https://idp.example.com", "alice")
    source_key = PoolKey(None, user_id, 1)
    target_key = PoolKey(tenant_id, user_id, 1)
    gen1_client = FakeClient("gen1")
    gen2_client = FakeClient("gen2")

    a = await pool.get(source_key, lambda: gen1_client)
    b = await pool.get(source_key, lambda: gen1_client)
    a_promoted = await pool.promote(a, target_key)
    assert a_promoted.client is gen1_client

    c = await pool.get(source_key, lambda: gen2_client)
    b_promoted = await pool.promote(b, target_key)

    assert b_promoted.client is gen1_client
    assert gen2_client.closed == 0
    assert pool._entries[source_key].leases == 1
    assert pool._entries[target_key].leases == 2

    await pool.release(a_promoted)
    await pool.release(b_promoted)
    await pool.release(c)
    assert pool._entries[target_key].leases == 0
    assert pool._entries[source_key].leases == 0
    await pool.aclose()
    assert gen1_client.closed == 1
    assert gen2_client.closed == 1


@pytest.mark.anyio
async def test_promote_target_checkout_leaves_other_generation_alone() -> None:
    """Review interleaving B: a target lease must not retire generation 2."""

    pool = ClientPool(max_clients=8)
    tenant_id = TenantId("https://gramps.example.com", "tree-1")
    user_id = UserId("https://idp.example.com", "alice")
    source_key = PoolKey(None, user_id, 1)
    target_key = PoolKey(tenant_id, user_id, 1)
    gen1_client = FakeClient("gen1")
    gen2_client = FakeClient("gen2")

    a = await pool.get(source_key, lambda: gen1_client)
    b = await pool.get(source_key, lambda: gen1_client)
    a_promoted = await pool.promote(a, target_key)

    c = await pool.get(source_key, lambda: gen2_client)
    d = await pool.get(source_key, lambda: gen2_client)
    c_promoted = await pool.promote(c, target_key)
    assert c_promoted.client is gen1_client
    assert gen2_client.closed == 0

    b_promoted = await pool.promote(b, target_key)
    assert b_promoted.client is gen1_client
    assert gen2_client.closed == 0
    assert d.client is gen2_client
    assert pool._entries[source_key].leases == 1
    assert pool._entries[target_key].leases == 3
    assert pool._retired == []

    await pool.release(a_promoted)
    await pool.release(b_promoted)
    await pool.release(c_promoted)
    await pool.release(d)
    assert pool._entries[target_key].leases == 0
    assert pool._entries[source_key].leases == 0
    await pool.aclose()
    assert gen1_client.closed == 1
    assert gen2_client.closed == 1


@pytest.mark.anyio
async def test_stale_retired_checkout_cannot_be_promoted_after_eviction() -> None:
    pool = ClientPool(max_clients=8)
    tenant_id = TenantId("https://gramps.example.com", "tree-1")
    user_id = UserId("https://idp.example.com", "alice")
    source_key = PoolKey(None, user_id, 1)
    target_key = PoolKey(tenant_id, user_id, 1)
    source_client = FakeClient("source")

    first = await pool.get(source_key, lambda: source_client)
    second = await pool.get(source_key, lambda: source_client)
    await pool.evict_credential_version(user_id, 2)
    assert source_client.closed == 0  # both checkouts are still active

    # The eviction floor is monotonic: neither a new stale key nor a stale
    # retired checkout can be re-inserted under the old version.
    with pytest.raises(StaleCredentialVersionError):
        await pool.get(target_key, lambda: FakeClient("target"))
    with pytest.raises(StaleCredentialVersionError):
        await pool.promote(first, target_key)
    assert source_client.closed == 0  # both leases remain active
    assert pool._retired[0].leases == 2

    await pool.release(second)
    assert source_client.closed == 0
    await pool.release(first)
    assert source_client.closed == 1
    await pool.aclose()
    assert source_client.closed == 1


@pytest.mark.anyio
async def test_concurrent_resolver_calls_release_all_leases(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    identity = IdentityConfig(mode="per-user", tree_id="tree1")
    provider = FakeProvider(
        CredentialRecord(
            issuer="https://idp.example.com",
            subject="alice",
            api_instance="https://gramps.example.com",
            username="alice",
            password="pw",
        )
    )
    pool = ClientPool(max_clients=8)

    def factory(
        _settings: Settings, _credentials: CredentialRecord
    ) -> FakeClient:
        return FakeClient("shared")

    async def tree_resolver(_client: Any, _settings: Settings) -> str:
        return "tree1"

    resolver = IdentityResolver(
        settings=settings,
        identity=identity,
        pool=pool,
        credential_provider=provider,
        client_factory=factory,
        tree_resolver=tree_resolver,
    )
    first, second = await asyncio.gather(
        resolver.resolve(
            make_token(subject="alice"), use_auth_context=False
        ),
        resolver.resolve(
            make_token(subject="alice"), use_auth_context=False
        ),
    )
    assert first.client is second.client
    assert first.release is not None and second.release is not None
    await asyncio.gather(first.release(), second.release())

    tenant_key = PoolKey(
        TenantId("https://gramps.example.com", "tree1"),
        UserId("https://idp.example.com", "alice"),
        1,
    )
    assert pool._entries[tenant_key].leases == 0
    await pool.aclose()
    assert first.client.closed == 1


@pytest.mark.anyio
async def test_pool_does_not_close_checked_out_clients_under_pressure() -> None:
    clock = [0.0]
    pool = ClientPool(
        max_clients=1, idle_ttl=100.0, clock=lambda: clock[0]
    )
    tenant_id = TenantId("https://gramps.example.com", "tree-1")
    alice = UserId("https://idp.example.com", "alice")
    bob = UserId("https://idp.example.com", "bob")
    carol = UserId("https://idp.example.com", "carol")
    a, b, c = FakeClient("a"), FakeClient("b"), FakeClient("c")

    # Alice holds a checkout. Bob's arrival must not close Alice's client,
    # even though the pool is at its configured bound.
    a_checkout = await pool.get(PoolKey(tenant_id, alice, 1), lambda: a)
    b_checkout = await pool.get(PoolKey(tenant_id, bob, 1), lambda: b)
    assert a_checkout.client is a
    assert b_checkout.client is b
    assert a.closed == 0
    assert b.closed == 0
    assert len(pool) == 2

    # Once Alice releases, her now-idle client is the eviction candidate.
    await pool.release(a_checkout)
    c_checkout = await pool.get(PoolKey(tenant_id, carol, 1), lambda: c)
    assert c_checkout.client is c
    assert a.closed == 1
    assert b.closed == 0
    assert c.closed == 0

    await pool.release(b_checkout)
    await pool.release(c_checkout)
    await pool.aclose()
    assert b.closed == 1
    assert c.closed == 1


@pytest.mark.anyio
async def test_resolver_with_configured_tree_and_one_entry_pool(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    identity = IdentityConfig(mode="per-user", tree_id="tree1")
    provider = FakeProvider(
        CredentialRecord(
            issuer="https://idp.example.com",
            subject="alice",
            api_instance="https://gramps.example.com",
            username="alice",
            password="pw",
        )
    )
    pool = ClientPool(max_clients=1)
    created: list[FakeClient] = []

    def factory(
        _settings: Settings, _credentials: CredentialRecord
    ) -> FakeClient:
        client = FakeClient(f"client-{len(created)}")
        created.append(client)
        return client

    async def tree_resolver(_client: Any, _settings: Settings) -> str:
        return "tree1"

    resolver = IdentityResolver(
        settings=settings,
        identity=identity,
        pool=pool,
        credential_provider=provider,
        client_factory=factory,
        tree_resolver=tree_resolver,
    )
    resolved = await resolver.resolve(
        make_token(subject="alice"), use_auth_context=False
    )

    assert resolved.tenant_id.tree_id == "tree1"
    assert resolved.client.closed == 0
    assert len(pool) == 1
    assert resolved.release is not None
    await resolved.release()
    await pool.aclose()
    assert resolved.client.closed == 1


@pytest.mark.anyio
async def test_tree_cache_is_bounded_and_purges_expired(
    tmp_path: Path,
) -> None:
    clock = [0.0]
    settings = make_settings(tmp_path)
    identity = IdentityConfig(mode="per-user")
    provider = FakeProvider(
        *(
            CredentialRecord(
                issuer="https://idp.example.com",
                subject=subject,
                api_instance="https://gramps.example.com",
                username=subject,
                password="pw",
            )
            for subject in ("alice", "bob", "carol", "dave")
        )
    )
    pool = ClientPool(max_clients=8)

    async def tree_resolver(_client: Any, _settings: Settings) -> str:
        return "tree-1"

    resolver = IdentityResolver(
        settings=settings,
        identity=identity,
        pool=pool,
        credential_provider=provider,
        client_factory=lambda _s, _c: FakeClient(),
        tree_resolver=tree_resolver,
        clock=lambda: clock[0],
        tree_cache_ttl=10.0,
        tree_cache_max=2,
    )

    for subject in ("alice", "bob"):
        resolved = await resolver.resolve(
            make_token(subject=subject), use_auth_context=False
        )
        assert resolved.release is not None
        await resolved.release()
    assert len(resolver._tree_cache) == 2

    clock[0] = 1.0
    resolved = await resolver.resolve(
        make_token(subject="carol"), use_auth_context=False
    )
    assert resolved.release is not None
    await resolved.release()
    assert len(resolver._tree_cache) == 2  # oldest entry evicted

    clock[0] = 11.0
    resolved = await resolver.resolve(
        make_token(subject="dave"), use_auth_context=False
    )
    assert resolved.release is not None
    await resolved.release()
    assert len(resolver._tree_cache) == 1  # expired entries purged
    await pool.aclose()


@pytest.mark.anyio
async def test_tool_errors_maps_missing_context_to_generic_authorization() -> None:
    @shared.tool_errors
    async def tool(_ctx: Any) -> str:
        raise MissingResolvedContextError(
            "no resolved identity for this request"
        )

    with pytest.raises(Exception) as excinfo:
        await tool(None)
    assert type(excinfo.value).__name__ == "ToolError"
    assert str(excinfo.value) == "Authorization failed"
    assert "resolved identity" not in str(excinfo.value)


def test_tenant_paths_local_and_scoped(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    local = TenantPaths.local_from_settings(settings)
    assert local.local is True
    assert local.data_dir == settings.data_dir
    assert local.journal_dir == settings.journal_dir
    assert local.review_dir == settings.review_dir
    assert local.diff_dir == settings.diff_dir
    assert local.semantic_index_path == settings.semantic_index_path
    assert local.monitor_db_path == settings.monitor_db_path

    tenant_id = TenantId("https://gramps.example.com", "../../evil")
    user_id = UserId("https://idp.example.com", "alice")
    scoped = TenantPaths.for_scope(tmp_path, tenant_id, user_id)
    assert scoped.local is False
    assert scoped.root.is_relative_to(tmp_path)
    assert ".." not in scoped.root.parts
    with pytest.raises(ValueError):
        scoped.path("../escape")


def test_sync_accessors_local_fallback_and_multitenant_fail_closed(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    legacy_client = FakeClient("legacy")
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={
                "client": legacy_client,
                "settings": settings,
            }
        )
    )

    assert shared.client(ctx) is legacy_client
    assert shared.principal(ctx) == local_principal()
    assert shared.tenant(ctx).identity_mode == "local"
    assert shared.tenant_paths(ctx).local is True

    for mode in ("per-user", "service"):
        ctx.request_context.lifespan_context["identity_mode"] = mode
        with pytest.raises(MissingResolvedContextError):
            shared.client(ctx)
        with pytest.raises(MissingResolvedContextError):
            shared.principal(ctx)
        with pytest.raises(MissingResolvedContextError):
            shared.tenant(ctx)
        with pytest.raises(MissingResolvedContextError):
            shared.tenant_paths(ctx)

    resolved_client = FakeClient("resolved")
    resolved = ResolvedContext(
        tenant=TenantContext(
            tenant_id=TenantId("https://gramps.example.com", "tree-1"),
            principal=local_principal(),
            identity_mode="per-user",
        ),
        client=resolved_client,
        paths=TenantPaths.for_scope(
            tmp_path,
            TenantId("https://gramps.example.com", "tree-1"),
            UserId("https://idp.example.com", "alice"),
        ),
    )
    with resolved_context_scope(resolved):
        assert shared.client(ctx) is resolved_client
        assert shared.tenant_paths(ctx) is resolved.paths
    assert current_resolved_context() is None


@pytest.mark.anyio
async def test_identity_middleware_sets_and_resets_context() -> None:
    resolved = ResolvedContext(
        tenant=TenantContext(
            tenant_id=TenantId("https://gramps.example.com", "tree-1"),
            principal=local_principal(),
            identity_mode="per-user",
        ),
        client=FakeClient("resolved"),
        paths=TenantPaths.local_from_settings(make_settings(Path("/tmp"))),
    )

    class StubResolver:
        def __init__(self) -> None:
            self.calls = 0

        async def resolve(self) -> ResolvedContext:
            self.calls += 1
            return resolved

    stub = StubResolver()
    state = {"identity_mode": "per-user", "identity_resolver": stub}
    middleware = IdentityMiddleware(state)
    seen: list[ResolvedContext | None] = []

    async def call_next(_ctx: Any) -> str:
        seen.append(current_resolved_context())
        return "ok"

    assert (
        await middleware(SimpleNamespace(request_id=1), call_next) == "ok"
    )
    assert seen == [resolved]
    assert stub.calls == 1
    assert current_resolved_context() is None

    # Notifications and local mode bypass resolution.
    assert (
        await middleware(SimpleNamespace(request_id=None), call_next) == "ok"
    )
    assert stub.calls == 1
    local_state = {"identity_mode": "local", "identity_resolver": stub}
    local_middleware = IdentityMiddleware(local_state)
    assert (
        await local_middleware(SimpleNamespace(request_id=2), call_next)
        == "ok"
    )
    assert stub.calls == 1

    with pytest.raises(MCPError):
        await IdentityMiddleware({"identity_mode": "per-user"})(
            SimpleNamespace(request_id=3), call_next
        )


@pytest.mark.anyio
async def test_identity_failures_do_not_log_tokens_or_subjects(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    settings = make_settings(tmp_path)
    identity = IdentityConfig(mode="per-user")
    resolver, _created = make_resolver(settings, identity, FakeProvider())

    class FailingResolver:
        async def resolve(self) -> ResolvedContext:
            raise AuthenticationError(
                "rejected token=super-secret subject=alice"
            )

    middleware = IdentityMiddleware(
        {"identity_mode": "per-user", "identity_resolver": FailingResolver()}
    )

    async def call_next(_ctx: Any) -> str:
        return "unreachable"

    with pytest.raises(MCPError):
        await middleware(SimpleNamespace(request_id=1), call_next)

    assert "super-secret" not in caplog.text
    assert "alice" not in caplog.text
    assert "AuthenticationError" in caplog.text

    token = make_token(token="another-secret", subject="alice")
    assert "another-secret" not in repr(token.claims)
    assert "another-secret" not in repr(resolver._identity)


# Independent WS1 regression tests (test-engineer pass).


class _TreeGate:
    """Deterministic gate for overlapping tree-resolution calls."""

    def __init__(self, count: int) -> None:
        self.entered = [asyncio.Event() for _ in range(count)]
        self.release = [asyncio.Event() for _ in range(count)]
        self.calls = 0

    async def __call__(_self, _client: Any, _settings: Settings) -> str:
        index = _self.calls
        _self.calls += 1
        _self.entered[index].set()
        await _self.release[index].wait()
        return "tree1"


def make_gated_resolver(
    tmp_path: Path,
    gate: _TreeGate,
    pool: ClientPool,
) -> tuple[IdentityResolver, list[FakeClient]]:
    settings = make_settings(tmp_path)
    identity = IdentityConfig(mode="per-user", tree_id="tree1")
    provider = FakeProvider(
        CredentialRecord(
            issuer="https://idp.example.com",
            subject="alice",
            api_instance="https://gramps.example.com",
            username="alice",
            password="pw",
        )
    )
    created: list[FakeClient] = []

    def factory(
        _settings: Settings, _credentials: CredentialRecord
    ) -> FakeClient:
        client = FakeClient(f"client-{len(created)}")
        created.append(client)
        return client

    resolver = IdentityResolver(
        settings=settings,
        identity=identity,
        pool=pool,
        credential_provider=provider,
        client_factory=factory,
        tree_resolver=gate,
        tree_cache_ttl=0,
    )
    return resolver, created


@pytest.mark.anyio
async def test_checkout_release_is_idempotent_and_ignores_later_checkouts() -> None:
    pool = ClientPool(max_clients=2)
    tenant = TenantId("https://gramps.example.com", "tree-1")
    user = UserId("https://idp.example.com", "alice")
    key = PoolKey(tenant, user, 1)
    client = FakeClient()

    first = await pool.get(key, lambda: client)
    await pool.release(first)
    second = await pool.get(key, lambda: FakeClient("unused"))
    assert second.client is client
    assert pool._entries[key].leases == 1

    # A stale handle must not release a later checkout of the same entry.
    await pool.release(first)
    assert pool._entries[key].leases == 1
    assert client.closed == 0

    await pool.release(second)
    assert pool._entries[key].leases == 0
    await pool.aclose()
    assert client.closed == 1


@pytest.mark.anyio
async def test_promote_rejects_released_checkout() -> None:
    pool = ClientPool()
    user = UserId("https://idp.example.com", "alice")
    source = PoolKey(None, user, 1)
    target = PoolKey(
        TenantId("https://gramps.example.com", "tree1"), user, 1
    )
    checkout = await pool.get(source, lambda: FakeClient())
    await pool.release(checkout)

    with pytest.raises(IdentityResolutionError):
        await pool.promote(checkout, target)
    assert pool.keys() == (source,)
    await pool.aclose()


@pytest.mark.anyio
async def test_promote_to_same_key_is_noop() -> None:
    pool = ClientPool()
    user = UserId("https://idp.example.com", "alice")
    key = PoolKey(None, user, 1)
    client = FakeClient()
    checkout = await pool.get(key, lambda: client)

    same = await pool.promote(checkout, key)

    assert same is checkout
    assert pool._entries[key].leases == 1
    await pool.release(same)
    assert pool._entries[key].leases == 0
    await pool.aclose()
    assert client.closed == 1


@pytest.mark.anyio
async def test_aclose_defers_leased_client_until_release() -> None:
    pool = ClientPool()
    user = UserId("https://idp.example.com", "alice")
    key = PoolKey(None, user, 1)
    client = FakeClient()
    checkout = await pool.get(key, lambda: client)

    await pool.aclose()

    assert client.closed == 0
    assert len(pool) == 0
    assert len(pool._retired) == 1
    await pool.release(checkout)
    assert client.closed == 1
    assert pool._retired == []
    # Release remains idempotent after shutdown completed the close.
    await pool.release(checkout)
    assert client.closed == 1


@pytest.mark.anyio
async def test_pool_awaits_async_client_factory() -> None:
    pool = ClientPool()
    user = UserId("https://idp.example.com", "alice")
    key = PoolKey(None, user, 1)
    created: list[FakeClient] = []

    async def factory() -> FakeClient:
        await asyncio.sleep(0)
        client = FakeClient("async")
        created.append(client)
        return client

    checkout = await pool.get(key, factory)
    assert checkout.client is created[0]
    await pool.release(checkout)
    await pool.aclose()
    assert created[0].closed == 1


@pytest.mark.anyio
async def test_resolver_failure_releases_bootstrap_checkout(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    identity = IdentityConfig(mode="per-user", tree_id="tree1")
    provider = FakeProvider(
        CredentialRecord(
            issuer="https://idp.example.com",
            subject="alice",
            api_instance="https://gramps.example.com",
            username="alice",
            password="pw",
        )
    )
    pool = ClientPool()
    created: list[FakeClient] = []

    def factory(
        _settings: Settings, _credentials: CredentialRecord
    ) -> FakeClient:
        client = FakeClient("bootstrap")
        created.append(client)
        return client

    async def failing_tree(_client: Any, _settings: Settings) -> str:
        raise RuntimeError("boom")

    resolver = IdentityResolver(
        settings=settings,
        identity=identity,
        pool=pool,
        credential_provider=provider,
        client_factory=factory,
        tree_resolver=failing_tree,
    )

    with pytest.raises(RuntimeError, match="boom"):
        await resolver.resolve(make_token(), use_auth_context=False)

    key = PoolKey(None, UserId("https://idp.example.com", "alice"), 1)
    assert pool._entries[key].leases == 0
    await pool.aclose()
    assert created[0].closed == 1


@pytest.mark.anyio
async def test_resolver_mixed_generation_keeps_newer_bootstrap_open(
    tmp_path: Path,
) -> None:
    """Interleaving A through the resolver: B must not close C's generation."""

    gate = _TreeGate(3)
    pool = ClientPool(max_clients=8)
    resolver, created = make_gated_resolver(tmp_path, gate, pool)
    token = make_token()

    a_task = asyncio.create_task(
        resolver.resolve(token, use_auth_context=False)
    )
    await asyncio.wait_for(gate.entered[0].wait(), 1)
    b_task = asyncio.create_task(
        resolver.resolve(token, use_auth_context=False)
    )
    await asyncio.wait_for(gate.entered[1].wait(), 1)
    gate.release[0].set()
    a = await a_task

    c_task = asyncio.create_task(
        resolver.resolve(token, use_auth_context=False)
    )
    await asyncio.wait_for(gate.entered[2].wait(), 1)
    assert len(created) == 2
    gate.release[1].set()
    b = await b_task

    # B's lease was on generation 1 (now the target); generation 2 is C's.
    assert created[1].closed == 0

    gate.release[2].set()
    c = await c_task
    assert c.client is created[0]
    assert created[1].closed == 1
    for resolved in (a, b, c):
        assert resolved.release is not None
        await resolved.release()

    key = PoolKey(
        TenantId("https://gramps.example.com", "tree1"),
        UserId("https://idp.example.com", "alice"),
        1,
    )
    assert pool._entries[key].leases == 0
    await pool.aclose()
    assert created[0].closed == 1


@pytest.mark.anyio
async def test_resolver_target_lease_does_not_close_other_generation(
    tmp_path: Path,
) -> None:
    """Interleaving B through the resolver: B must not take D's retired lease."""

    gate = _TreeGate(4)
    pool = ClientPool(max_clients=8)
    resolver, created = make_gated_resolver(tmp_path, gate, pool)
    token = make_token()

    a_task = asyncio.create_task(
        resolver.resolve(token, use_auth_context=False)
    )
    await asyncio.wait_for(gate.entered[0].wait(), 1)
    b_task = asyncio.create_task(
        resolver.resolve(token, use_auth_context=False)
    )
    await asyncio.wait_for(gate.entered[1].wait(), 1)
    gate.release[0].set()
    a = await a_task

    c_task = asyncio.create_task(
        resolver.resolve(token, use_auth_context=False)
    )
    await asyncio.wait_for(gate.entered[2].wait(), 1)
    d_task = asyncio.create_task(
        resolver.resolve(token, use_auth_context=False)
    )
    await asyncio.wait_for(gate.entered[3].wait(), 1)
    assert len(created) == 2

    gate.release[2].set()
    c = await c_task
    assert created[1].closed == 0
    gate.release[1].set()
    b = await b_task
    # B's lease is already on the target; D's retired generation stays open.
    assert created[1].closed == 0
    gate.release[3].set()
    d = await d_task
    assert d.client is created[0]
    assert created[1].closed == 1

    for resolved in (a, b, c, d):
        assert resolved.release is not None
        await resolved.release()
    key = PoolKey(
        TenantId("https://gramps.example.com", "tree1"),
        UserId("https://idp.example.com", "alice"),
        1,
    )
    assert pool._entries[key].leases == 0
    await pool.aclose()
    assert created[0].closed == 1
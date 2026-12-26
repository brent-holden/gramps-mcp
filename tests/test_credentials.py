from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import httpx
import pytest

from gramps_mcp.client import GrampsClient
from gramps_mcp.config import (
    IdentityConfig,
    Settings,
    default_credential_store_path,
)
from gramps_mcp.credentials import (
    CREDENTIAL_KEY_ENV,
    CREDENTIAL_KEY_FILE_ENV,
    CREDENTIAL_STORE_ENV,
    CredentialDecryptionError,
    CredentialKey,
    CredentialKeyError,
    CredentialKeyRing,
    CredentialStoreError,
    CredentialStoreLockedError,
    CredentialStoreProvider,
    CredentialStoreUnsupportedError,
    CredentialTokenSinkFactory,
    CredentialWriteBackDisabledError,
    EncryptedFileCredentialStore,
    StoredCredential,
    load_credential_key,
    load_key_from_file,
    write_key_file,
)
from gramps_mcp.identity import (
    ClientPool,
    CredentialRecord,
    CredentialWriteBackError,
    IdentityResolutionError,
    IdentityResolver,
    PoolKey,
    StaleCredentialVersionError,
    TenantId,
    TokenUpdate,
    UserId,
)

KEY_A = CredentialKey.from_bytes(bytes(range(32)))
KEY_B = CredentialKey.from_bytes(bytes(reversed(range(32))))
API = "https://gramps.example.com"
ISSUER = "https://idp.example.com"


def make_store(
    tmp_path: Path,
    key: CredentialKey = KEY_A,
    *,
    name: str = "credentials.json",
) -> EncryptedFileCredentialStore:
    return EncryptedFileCredentialStore(
        tmp_path / name, keyring=CredentialKeyRing(key)
    )


def make_record(
    subject: str = "alice",
    *,
    password: str = "s3cret-password",
    tree_id: str | None = None,
) -> CredentialRecord:
    return CredentialRecord(
        issuer=ISSUER,
        subject=subject,
        api_instance=API,
        username=f"{subject}-gramps",
        password=password,
        tree_id=tree_id,
    )


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "api_url": API,
        "username": "service-user",
        "password": "service-password",
        "data_dir": tmp_path / "data",
        "journal_dir": tmp_path / "journal",
        "review_dir": tmp_path / "reviews",
        "diff_dir": tmp_path / "diffs",
        "semantic_index_path": tmp_path / "semantic.sqlite3",
        "monitor_db_path": tmp_path / "monitor.sqlite3",
        "credential_store_path": tmp_path / "credentials.json",
    }
    values.update(overrides)
    return Settings(**values)


class FakeClient:
    def __init__(self, label: str = "client") -> None:
        self.label = label
        self.closed = 0

    async def aclose(self) -> None:
        self.closed += 1


@pytest.mark.anyio
async def test_save_load_and_ciphertext_only_disk(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    record = make_record(
        password="correct horse battery staple", tree_id="tree-secret"
    )
    version = await store.save(record)
    assert version == 1

    loaded = await store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert loaded is not None
    assert loaded.username == "alice-gramps"
    assert loaded.password == "correct horse battery staple"
    assert loaded.version == 1

    raw = store.path.read_bytes()
    for plaintext in (
        b"correct horse battery staple",
        b"alice-gramps",
        b"alice",
        b"idp.example.com",
        b"gramps.example.com",
        b"tree-secret",
        b"username_password",
    ):
        assert plaintext not in raw
    assert b"ciphertext" in raw


@pytest.mark.anyio
async def test_wrong_key_and_ciphertext_swap_fail_closed(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    await store.save(make_record("alice", password="alice-secret"))
    await store.save(make_record("bob", password="bob-secret"))

    wrong = EncryptedFileCredentialStore(
        store.path, keyring=CredentialKeyRing(KEY_B)
    )
    with pytest.raises(CredentialKeyError):
        await wrong.load(issuer=ISSUER, subject="alice", api_instance=API)

    container = json.loads(store.path.read_text())
    ids = sorted(container["records"])
    first, second = (container["records"][item] for item in ids)
    # Swap only the secret ciphertext; metadata stays bound to each record.
    first["ciphertext"], second["ciphertext"] = (
        second["ciphertext"],
        first["ciphertext"],
    )
    first["nonce"], second["nonce"] = second["nonce"], first["nonce"]
    store.path.write_text(json.dumps(container))

    with pytest.raises(CredentialDecryptionError):
        await store.load(issuer=ISSUER, subject="alice", api_instance=API)
    with pytest.raises(CredentialDecryptionError):
        await store.load(issuer=ISSUER, subject="bob", api_instance=API)


@pytest.mark.anyio
async def test_whole_record_swap_fails_metadata_authentication(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    await store.save(make_record("alice", password="alice-secret"))
    await store.save(make_record("bob", password="bob-secret"))
    container = json.loads(store.path.read_text())
    ids = sorted(container["records"])
    container["records"][ids[0]], container["records"][ids[1]] = (
        container["records"][ids[1]],
        container["records"][ids[0]],
    )
    store.path.write_text(json.dumps(container))
    with pytest.raises(CredentialDecryptionError):
        await store.load(issuer=ISSUER, subject="alice", api_instance=API)


@pytest.mark.anyio
async def test_token_write_back_increments_version_and_evicts_pool(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    await store.save(
        CredentialRecord(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            access_token="old-access",
            refresh_token="old-refresh",
            tree_id="tree-1",
        ),
        credential_type="token",
    )
    record = await store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert record is not None
    pool = ClientPool(max_clients=4)
    user_id = UserId(ISSUER, "alice")
    tenant_id = TenantId(API, "tree-1")
    client = FakeClient()
    checkout = await pool.get(
        PoolKey(tenant_id, user_id, record.version), lambda: client
    )

    sink = CredentialTokenSinkFactory(store, pool)(record)
    assert sink is not None
    new_version = await sink(
        TokenUpdate(access_token="new-access", refresh_token="new-refresh")
    )
    assert new_version == 2
    assert client.closed == 0  # in-flight lease keeps it open
    await pool.release(checkout)
    assert client.closed == 1

    updated = await store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert updated is not None
    assert updated.version == 2
    assert updated.access_token == "new-access"
    assert updated.refresh_token == "new-refresh"
    await pool.aclose()


@pytest.mark.anyio
async def test_write_back_failure_marks_unhealthy_and_evicts(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    await store.save(
        CredentialRecord(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            access_token="old-access",
            refresh_token="old-refresh",
        ),
        credential_type="token",
    )
    record = await store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert record is not None
    pool = ClientPool(max_clients=4)
    user_id = UserId(ISSUER, "alice")
    client = FakeClient()
    checkout = await pool.get(
        PoolKey(None, user_id, record.version), lambda: client
    )

    async def failing_update(**_kwargs: Any) -> int:
        raise OSError("disk full")

    store.update_tokens = failing_update  # type: ignore[method-assign]
    sink = CredentialTokenSinkFactory(store, pool)(record)
    assert sink is not None
    with pytest.raises(CredentialWriteBackError):
        await sink(TokenUpdate(access_token="new-access"))
    await pool.release(checkout)
    assert client.closed == 1

    # The failed write-back marked the record unhealthy; it is not reused.
    assert (
        await store.load(issuer=ISSUER, subject="alice", api_instance=API)
        is None
    )
    metadata = await store.list_metadata()
    assert metadata[0]["healthy"] is False
    await pool.aclose()


@pytest.mark.anyio
async def test_token_write_back_disabled_rejects_token_records(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    await store.save(
        CredentialRecord(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            access_token="access",
        ),
        credential_type="token",
    )
    provider = CredentialStoreProvider(
        store, allow_token_credentials=False
    )
    with pytest.raises(CredentialWriteBackDisabledError):
        await provider.load(
            issuer=ISSUER, subject="alice", api_instance=API
        )

    # Username/password records remain usable in write-back-disabled mode.
    await store.save(make_record("bob", password="bob-pw"))
    bob = await provider.load(
        issuer=ISSUER, subject="bob", api_instance=API
    )
    assert bob is not None
    assert bob.username == "bob-gramps"
    assert bob.password == "bob-pw"


@pytest.mark.anyio
async def test_rotation_reencrypts_all_records_and_recovers(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    for subject in ("alice", "bob", "carol"):
        await store.save(make_record(subject, password=f"pw-{subject}"))
    versions = {
        item["subject"]: item["version"]
        for item in await store.list_metadata()
    }

    result = await store.rotate(KEY_B)
    assert result["old_key_id"] == KEY_A.key_id
    assert result["new_key_id"] == KEY_B.key_id
    assert result["records"] == 3

    for subject in ("alice", "bob", "carol"):
        loaded = await store.load(
            issuer=ISSUER, subject=subject, api_instance=API
        )
        assert loaded is not None
        assert loaded.password == f"pw-{subject}"
        assert loaded.version == versions[subject]

    old_store = EncryptedFileCredentialStore(
        store.path, keyring=CredentialKeyRing(KEY_A)
    )
    with pytest.raises(CredentialKeyError):
        await old_store.load(
            issuer=ISSUER, subject="alice", api_instance=API
        )


@pytest.mark.anyio
async def test_interrupted_rotation_leaves_previous_file_and_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = make_store(tmp_path)
    await store.save(make_record("alice", password="alice-secret"))
    original = store.path.read_bytes()

    import gramps_mcp.credentials as credentials_module

    real_write = credentials_module._atomic_write_bytes

    def fail_on_store(path: Path, payload: bytes) -> None:
        if Path(path) == store.path:
            raise OSError("simulated crash")
        real_write(path, payload)

    monkeypatch.setattr(
        credentials_module, "_atomic_write_bytes", fail_on_store
    )
    with pytest.raises(OSError):
        await store.rotate(KEY_B)
    monkeypatch.setattr(
        credentials_module, "_atomic_write_bytes", real_write
    )

    assert store.path.read_bytes() == original
    assert store.backup_path.exists()
    loaded = await store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert loaded is not None
    assert loaded.password == "alice-secret"

    # A corrupt primary recovers from the previous-generation backup.
    store.backup_path.write_bytes(original)
    store.path.write_bytes(b"{not json")
    recovered = await store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert recovered is not None
    assert recovered.password == "alice-secret"


@pytest.mark.anyio
async def test_concurrent_refreshes_keep_all_records(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    for subject in ("alice", "bob"):
        await store.save(make_record(subject, password=f"pw-{subject}"))

    async def refresh(subject: str, count: int) -> None:
        for index in range(count):
            await store.update_tokens(
                issuer=ISSUER,
                subject=subject,
                api_instance=API,
                update=TokenUpdate(
                    access_token=f"{subject}-access-{index}",
                    refresh_token=f"{subject}-refresh-{index}",
                ),
            )

    await asyncio.gather(
        refresh("alice", 10),
        refresh("alice", 10),
        refresh("bob", 10),
        refresh("bob", 10),
    )
    for subject in ("alice", "bob"):
        loaded = await store.load(
            issuer=ISSUER, subject=subject, api_instance=API
        )
        assert loaded is not None
        assert loaded.version > 20
        assert loaded.access_token is not None
        assert loaded.access_token.startswith(subject)
        assert loaded.refresh_token is not None


@pytest.mark.anyio
async def test_concurrent_reads_during_refreshes(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.save(make_record("alice", password="pw-alice"))
    done = asyncio.Event()
    errors: list[BaseException] = []

    async def reader() -> None:
        while not done.is_set():
            try:
                loaded = await store.load(
                    issuer=ISSUER, subject="alice", api_instance=API
                )
                if loaded is None:
                    raise AssertionError("record disappeared during refresh")
            except BaseException as exc:  # pragma: no cover - failure path
                errors.append(exc)
                return
            await asyncio.sleep(0)

    async def writer() -> None:
        try:
            for index in range(25):
                await store.update_tokens(
                    issuer=ISSUER,
                    subject="alice",
                    api_instance=API,
                    update=TokenUpdate(
                        access_token=f"access-{index}",
                        refresh_token=f"refresh-{index}",
                    ),
                )
        finally:
            done.set()

    await asyncio.gather(
        writer(), reader(), reader(), reader(), reader()
    )
    assert not errors


@pytest.mark.anyio
async def test_subprocess_refreshes_do_not_lose_records(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    for subject in ("alice", "bob"):
        await store.save(make_record(subject, password=f"pw-{subject}"))

    script = textwrap.dedent(
        """
        import asyncio, os
        from gramps_mcp.credentials import (
            CredentialKey, CredentialKeyRing, EncryptedFileCredentialStore,
        )
        from gramps_mcp.identity import TokenUpdate

        async def main():
            key = CredentialKey.from_bytes(
                bytes.fromhex(os.environ["TEST_KEY_HEX"])
            )
            store = EncryptedFileCredentialStore(
                os.environ["TEST_STORE"],
                keyring=CredentialKeyRing(key),
            )
            for index in range(8):
                await store.update_tokens(
                    issuer=os.environ["TEST_ISSUER"],
                    subject=os.environ["TEST_SUBJECT"],
                    api_instance=os.environ["TEST_API"],
                    update=TokenUpdate(
                        access_token=f"{os.environ['TEST_SUBJECT']}-{index}",
                        refresh_token=f"r-{os.environ['TEST_SUBJECT']}-{index}",
                    ),
                )

        asyncio.run(main())
        """
    )
    repo_root = Path(__file__).resolve().parents[1]
    base_env = os.environ.copy()
    base_env.update(
        {
            "PYTHONPATH": os.pathsep.join(
                filter(
                    None,
                    [str(repo_root / "src"), base_env.get("PYTHONPATH", "")],
                )
            ),
            "TEST_KEY_HEX": KEY_A.material.hex(),
            "TEST_STORE": str(store.path),
            "TEST_ISSUER": ISSUER,
            "TEST_API": API,
        }
    )
    processes = []
    for subject in ("alice", "alice", "bob"):
        env = dict(base_env, TEST_SUBJECT=subject)
        processes.append(
            subprocess.Popen(
                [sys.executable, "-c", script],
                env=env,
                cwd=repo_root,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        )
    for process in processes:
        stdout, stderr = process.communicate(timeout=120)
        assert process.returncode == 0, stderr or stdout

    alice = await store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    bob = await store.load(
        issuer=ISSUER, subject="bob", api_instance=API
    )
    assert alice is not None and bob is not None
    # Versions come from the store-wide high-water counter, so they are
    # non-reusable and monotonic even across processes and record deletion.
    assert alice.version > 2
    assert bob.version > 2
    assert alice.version != bob.version
    # Two initial saves plus 3 processes x 8 updates: the cross-process lock
    # must not lose a single version increment or either record.
    container = json.loads(store.path.read_text())
    assert container["generation_counter"] == 2
    assert container["version_counter"] == 26
    assert len(container["records"]) == 2
    assert not list(tmp_path.glob(".credentials.json.*.tmp"))


@pytest.mark.anyio
async def test_gramps_client_persists_rotated_refresh_token() -> None:
    updates: list[TokenUpdate] = []

    async def sink(update: TokenUpdate) -> int:
        updates.append(update)
        return len(updates) + 1

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/token/":
            return httpx.Response(
                200,
                json={"access_token": "access-1", "refresh_token": "refresh-1"},
            )
        if request.url.path == "/api/token/refresh/":
            return httpx.Response(
                200,
                json={"access_token": "access-2", "refresh_token": "refresh-2"},
            )
        return httpx.Response(404, json={"message": "missing"})

    settings = Settings(
        api_url=API, username="alice", password="password"
    )
    client = GrampsClient(
        settings,
        transport=httpx.MockTransport(handler),
        token_sink=sink,
    )
    try:
        assert await client._token() == "access-1"
        client._access_token = None
        assert await client._token() == "access-2"
    finally:
        await client.aclose()
    assert updates[0].access_token == "access-1"
    assert updates[0].refresh_token == "refresh-1"
    assert updates[1].access_token == "access-2"
    assert updates[1].refresh_token == "refresh-2"


@pytest.mark.anyio
async def test_gramps_client_write_back_failure_fails_closed() -> None:
    calls = {"token": 0}

    async def failing_sink(_update: TokenUpdate) -> int:
        raise RuntimeError("store unavailable")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/token/":
            calls["token"] += 1
            return httpx.Response(
                200,
                json={"access_token": "access", "refresh_token": "refresh"},
            )
        return httpx.Response(404, json={"message": "missing"})

    settings = Settings(
        api_url=API, username="alice", password="password"
    )
    client = GrampsClient(
        settings,
        transport=httpx.MockTransport(handler),
        token_sink=failing_sink,
    )
    try:
        with pytest.raises(CredentialWriteBackError):
            await client._token()
        assert client._credential_unhealthy is True
        with pytest.raises(CredentialWriteBackError):
            await client._token()
        assert calls["token"] == 1  # no retry with stale material
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_per_user_resolution_isolated_and_no_service_fallback(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    await store.save(make_record("alice", password="alice-pw"))
    await store.save(make_record("bob", password="bob-pw"))
    settings = make_settings(tmp_path)
    identity = IdentityConfig(mode="per-user")
    created: list[tuple[str, CredentialRecord]] = []

    def factory(
        user_settings: Settings, credentials: CredentialRecord
    ) -> FakeClient:
        created.append((user_settings.username or "", credentials))
        return FakeClient(credentials.subject)

    async def tree_resolver(_client: Any, _settings: Settings) -> str:
        return "tree-1"

    resolver = IdentityResolver(
        settings=settings,
        identity=identity,
        pool=ClientPool(max_clients=4),
        credential_provider=store,
        client_factory=factory,
        tree_resolver=tree_resolver,
    )

    from mcp.server.auth.provider import AccessToken

    def token(subject: str) -> AccessToken:
        return AccessToken(
            token="token",
            client_id="client",
            scopes=["gramps"],
            subject=subject,
            claims={
                "auth_method": "jwt",
                "iss": ISSUER,
                "sub": subject,
            },
        )

    alice = await resolver.resolve(token("alice"))
    bob = await resolver.resolve(token("bob"))
    assert alice.client is not bob.client
    assert alice.tenant.user_id == UserId(ISSUER, "alice")
    assert bob.tenant.user_id == UserId(ISSUER, "bob")
    assert {item[0] for item in created} == {"alice-gramps", "bob-gramps"}
    assert alice.release is not None and bob.release is not None
    await alice.release()
    await bob.release()

    empty_store = make_store(tmp_path, name="empty.json")
    no_fallback = IdentityResolver(
        settings=settings,
        identity=identity,
        pool=ClientPool(max_clients=2),
        credential_provider=empty_store,
        client_factory=factory,
        tree_resolver=tree_resolver,
    )
    created_before = len(created)
    with pytest.raises(IdentityResolutionError):
        await no_fallback.resolve(token("alice"))
    # The missing per-user record must never fall back to the service
    # credentials in Settings or invoke the client factory.
    assert len(created) == created_before
    assert all(item[0] != "service-user" for item in created)
    await resolver._pool.aclose()
    await no_fallback._pool.aclose()


@pytest.mark.anyio
async def test_tree_binding_rejects_other_tree(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.save(make_record("alice", tree_id="tree-X"))
    settings = make_settings(tmp_path)

    async def tree_resolver(_client: Any, _settings: Settings) -> str:
        return "tree-Y"

    resolver = IdentityResolver(
        settings=settings,
        identity=IdentityConfig(mode="per-user"),
        pool=ClientPool(max_clients=2),
        credential_provider=store,
        client_factory=lambda _settings, _credentials: FakeClient(),
        tree_resolver=tree_resolver,
    )
    from mcp.server.auth.provider import AccessToken

    token = AccessToken(
        token="token",
        client_id="client",
        scopes=["gramps"],
        subject="alice",
        claims={"auth_method": "jwt", "iss": ISSUER, "sub": "alice"},
    )
    with pytest.raises(IdentityResolutionError, match="different tree"):
        await resolver.resolve(token)
    await resolver._pool.aclose()


def test_key_sources_and_permissions(tmp_path: Path) -> None:
    if os.name == "nt":
        pytest.skip("POSIX mode-bit assertions require POSIX")
    key_file = tmp_path / "credential-key"
    key_file.write_text(base64.b64encode(KEY_A.material).decode() + "\n")
    key_file.chmod(0o600)
    assert load_credential_key(key_file=key_file).key_id == KEY_A.key_id

    key_file.chmod(0o640)
    with pytest.raises(CredentialKeyError, match="group/other"):
        load_credential_key(key_file=key_file)

    env = {
        CREDENTIAL_KEY_ENV: base64.b64encode(KEY_A.material).decode(),
        CREDENTIAL_KEY_FILE_ENV: str(key_file),
    }
    with pytest.raises(CredentialKeyError, match="only one"):
        load_credential_key(env=env)

    with pytest.raises(CredentialKeyError, match="32 bytes"):
        load_credential_key(env={CREDENTIAL_KEY_ENV: "AAAA"})
    with pytest.raises(CredentialKeyError, match="base64"):
        load_credential_key(env={CREDENTIAL_KEY_ENV: "not base64!"})
    valid = base64.b64encode(KEY_A.material).decode("ascii")
    for malformed in (
        valid + "!",
        "!" + valid,
        valid[:8] + "!" + valid[8:],
    ):
        with pytest.raises(CredentialKeyError, match="base64"):
            load_credential_key(env={CREDENTIAL_KEY_ENV: malformed})
    urlsafe = base64.urlsafe_b64encode(KEY_A.material).decode("ascii")
    assert (
        load_credential_key(env={CREDENTIAL_KEY_ENV: urlsafe}).key_id
        == KEY_A.key_id
    )
    with pytest.raises(CredentialKeyError, match="no credential key"):
        load_credential_key(env={})


def test_posix_store_permissions(tmp_path: Path) -> None:
    if os.name == "nt":
        pytest.skip("POSIX mode bits are not available on Windows")
    store = make_store(tmp_path)
    asyncio.run(store.save(make_record()))
    assert stat.S_IMODE(store.path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600


def test_secret_redaction_in_repr(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    stored = StoredCredential(
        issuer=ISSUER,
        subject="alice",
        api_instance=API,
        credential_type="username_password",
        username="alice",
        password="super-secret-password",
        access_token="super-secret-access",
        refresh_token="super-secret-refresh",
    )
    for rendered in (
        repr(store),
        repr(KEY_A),
        repr(CredentialKeyRing(KEY_A)),
        repr(stored),
    ):
        assert "super-secret" not in rendered
        assert KEY_A.material.hex() not in rendered
    assert KEY_A.key_id in repr(store)


@pytest.mark.anyio
async def test_delete_and_list_metadata(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.save(make_record("alice"))
    await store.save(make_record("bob"))
    metadata = await store.list_metadata()
    assert [item["subject"] for item in metadata] == ["alice", "bob"]
    assert all("password" not in item for item in metadata)
    assert all("access_token" not in item for item in metadata)
    assert await store.delete(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert not await store.delete(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert [
        item["subject"] for item in await store.list_metadata()
    ] == ["bob"]

@pytest.mark.anyio
@pytest.mark.parametrize("configured_tree", [False, True])
async def test_bootstrap_refresh_uses_latest_credential_version(
    tmp_path: Path, configured_tree: bool
) -> None:
    """A refresh during the bootstrap tree call must not leave the tenant
    client on the pre-refresh credential snapshot."""

    store = make_store(tmp_path)
    await store.save(
        CredentialRecord(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            access_token="old-access",
            refresh_token="old-refresh",
        ),
        credential_type="token",
    )
    pool = ClientPool(max_clients=4)
    sink_factory = CredentialTokenSinkFactory(store, pool)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/token/refresh/":
            assert request.headers["Authorization"] == "Bearer old-refresh"
            return httpx.Response(
                200,
                json={
                    "access_token": "new-access",
                    "refresh_token": "new-refresh",
                },
            )
        return httpx.Response(404, json={"message": "missing"})

    transport = httpx.MockTransport(handler)

    def client_factory(
        user_settings: Settings, credentials: CredentialRecord
    ) -> GrampsClient:
        return GrampsClient(
            user_settings,
            transport=transport,
            token_sink=sink_factory(credentials),
        )

    tree_calls = {"count": 0}

    async def tree_resolver(client: Any, _settings: Settings) -> str:
        tree_calls["count"] += 1
        if tree_calls["count"] == 1:
            # Simulate the authenticated bootstrap tree request hitting an
            # expired access token.  The resolver re-resolves the tree with
            # the refreshed credential, which must not refresh again.
            await client._set_access_token(None)
            assert await client._token() == "new-access"
        return "tree-1"

    resolver = IdentityResolver(
        settings=make_settings(tmp_path),
        identity=IdentityConfig(
            mode="per-user",
            tree_id="tree-1" if configured_tree else None,
        ),
        pool=pool,
        credential_provider=store,
        token_sink_factory=sink_factory,
        client_factory=client_factory,
        tree_resolver=tree_resolver,
    )
    from mcp.server.auth.provider import AccessToken

    token = AccessToken(
        token="token",
        client_id="client",
        scopes=["gramps"],
        subject="alice",
        claims={"auth_method": "jwt", "iss": ISSUER, "sub": "alice"},
    )
    resolved = await resolver.resolve(token)
    try:
        assert resolved.tenant.credential_version == 2
        assert resolved.client.settings.access_token == "new-access"
        assert resolved.client.settings.refresh_token == "new-refresh"
        assert resolved.client._access_token == "new-access"
        assert all(
            key.credential_version == 2 for key in pool.keys()
        )
        assert (
            resolver._tree_cache[
                (API, UserId(ISSUER, "alice").key, 2)
            ][1]
            == "tree-1"
        )
        assert (
            API,
            UserId(ISSUER, "alice").key,
            1,
        ) not in resolver._tree_cache
        assert tree_calls["count"] == 2
    finally:
        if resolved.release is not None:
            await resolved.release()
        await pool.aclose()

    stored = await store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert stored is not None
    assert stored.version == 2
    assert stored.access_token == "new-access"
    assert stored.refresh_token == "new-refresh"


@pytest.mark.anyio
async def test_stale_backup_cannot_roll_back_rotation_via_mutations(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    await store.save(make_record("alice", password="alice-pw"))
    await store.save(make_record("bob", password="bob-pw"))
    pre_rotation = store.path.read_bytes()
    await store.rotate(KEY_B)
    new_primary = store.path.read_bytes()
    # Simulate a crash after the new primary was installed but before the
    # previous-generation backup was removed.
    store.backup_path.write_bytes(pre_rotation)

    old_store = EncryptedFileCredentialStore(
        store.path, keyring=CredentialKeyRing(KEY_A)
    )
    new_store = EncryptedFileCredentialStore(
        store.path, keyring=CredentialKeyRing(KEY_B)
    )

    # The old key may still read the previous generation.
    old_view = await old_store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert old_view is not None
    assert old_view.password == "alice-pw"

    mutations = (
        lambda: old_store.save(make_record("carol", password="carol-pw")),
        lambda: old_store.delete(
            issuer=ISSUER, subject="alice", api_instance=API
        ),
        lambda: old_store.update_tokens(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            update=TokenUpdate(access_token="stale"),
        ),
        lambda: old_store.mark_unhealthy(
            issuer=ISSUER, subject="alice", api_instance=API
        ),
        lambda: old_store.rotate(CredentialKey.from_bytes(b"3" * 32)),
    )
    for mutate in mutations:
        with pytest.raises(CredentialKeyError):
            await mutate()
        assert store.path.read_bytes() == new_primary
        assert store.backup_path.exists()
        for subject, password in (
            ("alice", "alice-pw"),
            ("bob", "bob-pw"),
        ):
            loaded = await new_store.load(
                issuer=ISSUER, subject=subject, api_instance=API
            )
            assert loaded is not None
            assert loaded.password == password
    assert await new_store.load(
        issuer=ISSUER, subject="carol", api_instance=API
    ) is None


def test_write_key_file_does_not_chmod_existing_directory(
    tmp_path: Path,
) -> None:
    if os.name == "nt":
        pytest.skip("POSIX mode bits are not available on Windows")
    directory = tmp_path / "shared"
    directory.mkdir()
    directory.chmod(0o777)
    key = write_key_file(directory / "new-key", KEY_B.material)
    assert key.key_id == KEY_B.key_id
    assert stat.S_IMODE(directory.stat().st_mode) == 0o777
    assert stat.S_IMODE((directory / "new-key").stat().st_mode) == 0o600


@pytest.mark.anyio
async def test_broad_store_permissions_fail_closed(
    tmp_path: Path,
) -> None:
    if os.name == "nt":
        pytest.skip("POSIX mode bits are not available on Windows")
    store = make_store(tmp_path)
    await store.save(make_record("alice"))

    store.path.chmod(0o644)
    mutations = (
        lambda: store.save(make_record("bob")),
        lambda: store.delete(
            issuer=ISSUER, subject="alice", api_instance=API
        ),
        lambda: store.update_tokens(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            update=TokenUpdate(access_token="new-access"),
        ),
        lambda: store.mark_unhealthy(
            issuer=ISSUER, subject="alice", api_instance=API
        ),
        lambda: store.rotate(KEY_B),
    )
    for mutate in mutations:
        with pytest.raises(CredentialStoreError, match="chmod 600"):
            await mutate()
    with pytest.raises(CredentialStoreError, match="chmod 600"):
        await store.load(
            issuer=ISSUER, subject="alice", api_instance=API
        )
    with pytest.raises(CredentialStoreError, match="chmod 600"):
        await store.list_metadata()
    status = await store.check()
    assert status["ok"] is False
    assert "chmod 600" in status.get("detail", "")

    store.path.chmod(0o600)
    store.path.parent.chmod(0o755)
    with pytest.raises(CredentialStoreError, match="chmod 700"):
        await store.save(make_record("bob"))
    with pytest.raises(CredentialStoreError, match="chmod 700"):
        await store.load(
            issuer=ISSUER, subject="alice", api_instance=API
        )
    status = await store.check()
    assert status["ok"] is False
    assert "chmod 700" in status.get("detail", "")


@pytest.mark.anyio
async def test_malformed_nonce_raises_decryption_error(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    await store.save(make_record("alice"))
    container = json.loads(store.path.read_text())
    record_id = next(iter(container["records"]))
    container["records"][record_id]["nonce"] = base64.b64encode(
        b"x"
    ).decode("ascii")
    store.path.write_text(json.dumps(container))
    with pytest.raises(CredentialDecryptionError):
        await store.load(
            issuer=ISSUER, subject="alice", api_instance=API
        )


@pytest.mark.anyio
async def test_corrupt_primary_recovers_from_backup(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    await store.save(make_record("alice", password="alice-pw"))
    store.backup_path.write_bytes(store.path.read_bytes())
    store.path.write_bytes(b"{not json")
    loaded = await store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert loaded is not None
    assert loaded.password == "alice-pw"


@pytest.mark.anyio
async def test_rotation_warns_when_backup_cleanup_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    store = make_store(tmp_path)
    await store.save(make_record("alice", password="alice-pw"))
    original_unlink = Path.unlink

    def fail_backup_unlink(path: Path, *args: Any, **kwargs: Any) -> None:
        if path == store.backup_path:
            raise OSError("backup is locked")
        original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_backup_unlink)
    with caplog.at_level(logging.WARNING, logger="gramps_mcp.credentials"):
        result = await store.rotate(KEY_B)
    assert result["backup_removed"] is False
    assert "backup cleanup failed" in caplog.text
    loaded = await store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert loaded is not None
    assert loaded.password == "alice-pw"


@pytest.mark.anyio
async def test_pool_version_floor_rejects_stale_reinsertion() -> None:
    pool = ClientPool(max_clients=4)
    user_id = UserId(ISSUER, "alice")
    client = FakeClient()
    checkout = await pool.get(PoolKey(None, user_id, 1), lambda: client)
    await pool.evict_credential_version(user_id, 2)
    assert pool.version_floor(user_id) == 2
    with pytest.raises(StaleCredentialVersionError):
        await pool.get(PoolKey(None, user_id, 1), lambda: FakeClient())
    with pytest.raises(StaleCredentialVersionError):
        await pool.promote(checkout, PoolKey(None, user_id, 1))
    assert len(pool) == 0
    await pool.release(checkout)
    assert client.closed == 1
    await pool.aclose()


@pytest.mark.anyio
async def test_concurrent_refresh_after_reload_retries_with_latest(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    await store.save(
        CredentialRecord(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            access_token="old-access",
            refresh_token="old-refresh",
        ),
        credential_type="token",
    )
    pool = ClientPool(max_clients=4)
    sink_factory = CredentialTokenSinkFactory(store, pool)
    user_id = UserId(ISSUER, "alice")

    class RacingProvider:
        def __init__(self) -> None:
            self.calls = 0

        async def load(
            self,
            *,
            issuer: str,
            subject: str,
            api_instance: str,
        ) -> CredentialRecord | None:
            record = await store.load(
                issuer=issuer,
                subject=subject,
                api_instance=api_instance,
            )
            self.calls += 1
            if self.calls == 2:
                # A second request refreshes and evicts after the resolver's
                # post-bootstrap reload but before tenant-client construction.
                await store.update_tokens(
                    issuer=issuer,
                    subject=subject,
                    api_instance=api_instance,
                    update=TokenUpdate(
                        access_token="access-2",
                        refresh_token="refresh-2",
                    ),
                )
                await pool.evict_credential_version(user_id, 3)
            return record

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/token/refresh/":
            assert request.headers["Authorization"] == "Bearer old-refresh"
            return httpx.Response(
                200,
                json={
                    "access_token": "access-1",
                    "refresh_token": "refresh-1",
                },
            )
        return httpx.Response(404, json={"message": "missing"})

    transport = httpx.MockTransport(handler)

    def client_factory(
        user_settings: Settings, credentials: CredentialRecord
    ) -> GrampsClient:
        return GrampsClient(
            user_settings,
            transport=transport,
            token_sink=sink_factory(credentials),
        )

    tree_calls = {"count": 0}

    async def tree_resolver(client: Any, _settings: Settings) -> str:
        tree_calls["count"] += 1
        if tree_calls["count"] == 1:
            await client._set_access_token(None)
            assert await client._token() == "access-1"
        return "tree-1"

    resolver = IdentityResolver(
        settings=make_settings(tmp_path),
        identity=IdentityConfig(mode="per-user"),
        pool=pool,
        credential_provider=RacingProvider(),
        token_sink_factory=sink_factory,
        client_factory=client_factory,
        tree_resolver=tree_resolver,
    )
    from mcp.server.auth.provider import AccessToken

    token = AccessToken(
        token="token",
        client_id="client",
        scopes=["gramps"],
        subject="alice",
        claims={"auth_method": "jwt", "iss": ISSUER, "sub": "alice"},
    )
    resolved = await resolver.resolve(token)
    try:
        assert resolved.tenant.credential_version == 3
        assert resolved.client.settings.access_token == "access-2"
        assert resolved.client.settings.refresh_token == "refresh-2"
        assert pool.version_floor(user_id) == 3
        assert all(
            key.credential_version == 3 for key in pool.keys()
        )
        assert (
            API,
            UserId(ISSUER, "alice").key,
            2,
        ) not in resolver._tree_cache
        assert tree_calls["count"] == 2
    finally:
        if resolved.release is not None:
            await resolved.release()
        await pool.aclose()


@pytest.mark.anyio
async def test_credential_replacement_during_bootstrap_reresolves_tree(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    await store.save(
        CredentialRecord(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            username="alice-gramps",
            password="alice-pw",
        )
    )

    class ReplaceProvider:
        def __init__(self) -> None:
            self.calls = 0

        async def load(
            self,
            *,
            issuer: str,
            subject: str,
            api_instance: str,
        ) -> CredentialRecord | None:
            self.calls += 1
            if self.calls == 2:
                await store.save(
                    CredentialRecord(
                        issuer=ISSUER,
                        subject="alice",
                        api_instance=API,
                        username="bob-gramps",
                        password="bob-pw",
                    )
                )
            return await store.load(
                issuer=issuer,
                subject=subject,
                api_instance=api_instance,
            )

    tree_calls: list[str] = []

    async def tree_resolver(_client: Any, settings: Settings) -> str:
        username = settings.username or ""
        tree_calls.append(username)
        return "tree-A" if username == "alice-gramps" else "tree-B"

    resolver = IdentityResolver(
        settings=make_settings(tmp_path),
        identity=IdentityConfig(mode="per-user"),
        pool=ClientPool(max_clients=4),
        credential_provider=ReplaceProvider(),
        client_factory=lambda _settings, credentials: FakeClient(
            credentials.username or ""
        ),
        tree_resolver=tree_resolver,
    )
    from mcp.server.auth.provider import AccessToken

    token = AccessToken(
        token="token",
        client_id="client",
        scopes=["gramps"],
        subject="alice",
        claims={"auth_method": "jwt", "iss": ISSUER, "sub": "alice"},
    )
    first = await resolver.resolve(token)
    assert first.tenant.tenant_id.tree_id == "tree-B"
    assert first.tenant.credential_version == 2
    assert first.client.label == "bob-gramps"
    assert tree_calls == ["alice-gramps", "bob-gramps"]
    assert (
        resolver._tree_cache[
            (API, UserId(ISSUER, "alice").key, 2)
        ][1]
        == "tree-B"
    )
    assert (
        API,
        UserId(ISSUER, "alice").key,
        1,
    ) not in resolver._tree_cache
    if first.release is not None:
        await first.release()

    second = await resolver.resolve(token)
    assert second.tenant.tenant_id.tree_id == "tree-B"
    assert second.client.label == "bob-gramps"
    assert tree_calls == ["alice-gramps", "bob-gramps"]
    if second.release is not None:
        await second.release()
    await resolver._pool.aclose()


@pytest.mark.anyio
async def test_unsupported_schema_primary_is_not_overwritten_from_backup(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    await store.save(make_record("alice", password="alice-pw"))
    backup = store.path.read_bytes()
    container = json.loads(backup)
    container["schema_version"] = 999
    primary = json.dumps(container).encode("utf-8")
    store.path.write_bytes(primary)
    store.backup_path.write_bytes(backup)

    old_store = EncryptedFileCredentialStore(
        store.path, keyring=CredentialKeyRing(KEY_A)
    )
    # Read-only recovery from the previous generation remains available.
    loaded = await old_store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert loaded is not None
    assert loaded.password == "alice-pw"

    mutations = (
        lambda: old_store.save(make_record("bob", password="bob-pw")),
        lambda: old_store.delete(
            issuer=ISSUER, subject="alice", api_instance=API
        ),
        lambda: old_store.update_tokens(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            update=TokenUpdate(access_token="stale"),
        ),
        lambda: old_store.mark_unhealthy(
            issuer=ISSUER, subject="alice", api_instance=API
        ),
        lambda: old_store.rotate(KEY_B),
    )
    for mutate in mutations:
        with pytest.raises(CredentialStoreUnsupportedError):
            await mutate()
        assert store.path.read_bytes() == primary
        assert store.backup_path.read_bytes() == backup


@pytest.mark.anyio
async def test_stale_token_sink_cannot_overwrite_replacement(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    await store.save(
        CredentialRecord(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            access_token="A1",
            refresh_token="Ar1",
        ),
        credential_type="token",
    )
    original = await store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert original is not None
    assert original.generation == 1
    pool = ClientPool(max_clients=4)
    sink = CredentialTokenSinkFactory(store, pool)(original)
    assert sink is not None

    await store.save(
        CredentialRecord(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            access_token="B1",
            refresh_token="Br1",
        ),
        credential_type="token",
    )
    replacement = await store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert replacement is not None
    assert replacement.version == 2
    assert replacement.generation == 2

    assert (
        await sink(
            TokenUpdate(access_token="A2", refresh_token="Ar2")
        )
        == 2
    )
    after = await store.load_stored(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert after is not None
    assert after.version == 2
    assert after.generation == 2
    assert after.access_token == "B1"
    assert after.refresh_token == "Br1"
    assert after.healthy is True
    await pool.aclose()


@pytest.mark.anyio
async def test_stale_sink_failure_does_not_mark_replacement_unhealthy(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    await store.save(
        CredentialRecord(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            access_token="A1",
            refresh_token="Ar1",
        ),
        credential_type="token",
    )
    original = await store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert original is not None
    pool = ClientPool(max_clients=4)
    sink = CredentialTokenSinkFactory(store, pool)(original)
    assert sink is not None
    await store.save(
        CredentialRecord(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            access_token="B1",
            refresh_token="Br1",
        ),
        credential_type="token",
    )

    async def failing_update(**_kwargs: Any) -> int:
        raise OSError("simulated write failure")

    store.update_tokens = failing_update  # type: ignore[method-assign]
    with pytest.raises(CredentialWriteBackError):
        await sink(TokenUpdate(access_token="A2"))

    after = await store.load_stored(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert after is not None
    assert after.version == 2
    assert after.generation == 2
    assert after.access_token == "B1"
    assert after.refresh_token == "Br1"
    assert after.healthy is True
    await pool.aclose()


@pytest.mark.anyio
async def test_same_generation_refreshes_still_write(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.save(
        CredentialRecord(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            access_token="A1",
            refresh_token="Ar1",
        ),
        credential_type="token",
    )
    original = await store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert original is not None
    pool = ClientPool(max_clients=4)
    first = CredentialTokenSinkFactory(store, pool)(original)
    second = CredentialTokenSinkFactory(store, pool)(original)
    assert first is not None and second is not None
    await first(TokenUpdate(access_token="A2", refresh_token="Ar2"))
    await second(TokenUpdate(access_token="A3", refresh_token="Ar3"))
    after = await store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert after is not None
    assert after.version == 3
    assert after.generation == 1
    assert after.access_token == "A3"
    assert after.refresh_token == "Ar3"
    await pool.aclose()


@pytest.mark.anyio
async def test_cross_version_promote_does_not_rekey_stale_client() -> None:
    pool = ClientPool(max_clients=4)
    user_id = UserId(ISSUER, "alice")
    tenant_id = TenantId(API, "tree-1")
    source_key = PoolKey(None, user_id, 1)
    target_key = PoolKey(tenant_id, user_id, 2)
    source = FakeClient("v1")
    checkout = await pool.get(source_key, lambda: source)
    with pytest.raises(StaleCredentialVersionError):
        await pool.promote(checkout, target_key)
    assert pool.keys() == (source_key,)
    assert pool.version_floor(user_id) == 1

    target = await pool.get(target_key, lambda: FakeClient("v2"))
    assert target.client.label == "v2"
    assert pool.version_floor(user_id) == 2
    await pool.release(checkout)
    await pool.release(target)
    await pool.aclose()


@pytest.mark.anyio
async def test_evict_version_zero_without_floor_entry() -> None:
    pool = ClientPool(max_clients=2)
    user_id = UserId(ISSUER, "alice")
    await pool.evict_credential_version(user_id, 0)
    assert pool.version_floor(user_id) == 0
    checkout = await pool.get(
        PoolKey(None, user_id, 0), lambda: FakeClient("local")
    )
    await pool.evict_credential_version(user_id, 0)
    assert len(pool) == 1
    await pool.release(checkout)
    await pool.aclose()


@pytest.mark.anyio
async def test_delete_recreate_stale_sink_cannot_overwrite(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    await store.save(
        CredentialRecord(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            access_token="A1",
            refresh_token="Ar1",
        ),
        credential_type="token",
    )
    original = await store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert original is not None
    pool = ClientPool(max_clients=4)
    sink = CredentialTokenSinkFactory(store, pool)(original)
    assert sink is not None

    assert await store.delete(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    await store.save(
        CredentialRecord(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            access_token="B1",
            refresh_token="Br1",
        ),
        credential_type="token",
    )
    replacement = await store.load_stored(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert replacement is not None
    assert replacement.version > original.version
    assert replacement.generation > original.generation

    assert (
        await sink(
            TokenUpdate(access_token="A2", refresh_token="Ar2")
        )
        == replacement.version
    )
    after = await store.load_stored(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert after is not None
    assert after.version == replacement.version
    assert after.generation == replacement.generation
    assert after.access_token == "B1"
    assert after.refresh_token == "Br1"
    assert after.healthy is True
    await pool.aclose()


@pytest.mark.anyio
async def test_delete_recreate_stale_mark_unhealthy_is_noop(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    await store.save(
        CredentialRecord(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            access_token="A1",
            refresh_token="Ar1",
        ),
        credential_type="token",
    )
    original = await store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert original is not None
    await store.delete(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    await store.save(
        CredentialRecord(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            access_token="B1",
            refresh_token="Br1",
        ),
        credential_type="token",
    )
    replacement = await store.load_stored(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert replacement is not None

    # Direct stale failure path.
    assert (
        await store.mark_unhealthy(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            expected_generation=original.generation,
        )
        == replacement.version
    )
    after = await store.load_stored(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert after is not None
    assert after.version == replacement.version
    assert after.healthy is True

    # Stale sink failure path (update raises, then mark_unhealthy is called).
    pool = ClientPool(max_clients=4)
    sink = CredentialTokenSinkFactory(store, pool)(original)
    assert sink is not None

    async def failing_update(**_kwargs: Any) -> int:
        raise OSError("simulated write failure")

    store.update_tokens = failing_update  # type: ignore[method-assign]
    with pytest.raises(CredentialWriteBackError):
        await sink(TokenUpdate(access_token="A2"))
    after = await store.load_stored(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert after is not None
    assert after.version == replacement.version
    assert after.generation == replacement.generation
    assert after.access_token == "B1"
    assert after.healthy is True
    await pool.aclose()


@pytest.mark.anyio
async def test_delete_recreate_is_immediately_usable_with_live_pool(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    await store.save(
        CredentialRecord(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            access_token="A1",
            refresh_token="Ar1",
        ),
        credential_type="token",
    )
    original = await store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert original is not None
    pool = ClientPool(max_clients=4)
    sink = CredentialTokenSinkFactory(store, pool)(original)
    assert sink is not None

    async def tree_resolver(_client: Any, _settings: Settings) -> str:
        return "tree-1"

    resolver = IdentityResolver(
        settings=make_settings(tmp_path),
        identity=IdentityConfig(mode="per-user"),
        pool=pool,
        credential_provider=store,
        client_factory=lambda _settings, credentials: FakeClient(
            credentials.access_token or ""
        ),
        tree_resolver=tree_resolver,
    )
    from mcp.server.auth.provider import AccessToken

    token = AccessToken(
        token="token",
        client_id="client",
        scopes=["gramps"],
        subject="alice",
        claims={"auth_method": "jwt", "iss": ISSUER, "sub": "alice"},
    )
    first = await resolver.resolve(token)
    assert first.tenant.credential_version == 1
    if first.release is not None:
        await first.release()

    # Raise the live pool floor with a replacement save.
    await store.save(
        CredentialRecord(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            access_token="A2",
            refresh_token="Ar2",
        ),
        credential_type="token",
    )
    second = await resolver.resolve(token)
    assert second.tenant.credential_version == 2
    if second.release is not None:
        await second.release()

    assert await store.delete(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    await store.save(
        CredentialRecord(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            access_token="B1",
            refresh_token="Br1",
        ),
        credential_type="token",
    )
    replacement = await store.load_stored(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert replacement is not None
    assert replacement.version > 2
    assert replacement.generation > original.generation

    third = await resolver.resolve(token)
    assert third.tenant.credential_version == replacement.version
    assert third.client.label == "B1"
    if third.release is not None:
        await third.release()

    # The pre-delete sink remains inert against the re-created record.
    assert (
        await sink(
            TokenUpdate(access_token="A3", refresh_token="Ar3")
        )
        == replacement.version
    )
    after = await store.load_stored(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert after is not None
    assert after.version == replacement.version
    assert after.generation == replacement.generation
    assert after.access_token == "B1"
    assert after.refresh_token == "Br1"
    assert after.healthy is True
    await pool.aclose()


@pytest.mark.anyio
async def test_keyring_decrypt_only_and_rotation_reencrypts(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    await store.save(make_record("alice", password="alice-pw"))

    ring = CredentialKeyRing(KEY_A, KEY_B)
    assert ring.active.key_id == KEY_A.key_id
    assert ring.key_for(KEY_B.key_id) == KEY_B
    promoted = ring.with_active(KEY_B)
    assert promoted.active.key_id == KEY_B.key_id
    assert promoted.key_for(KEY_A.key_id) == KEY_A

    # A decrypt-only key can read the old generation, but rotation must
    # re-encrypt every record under the new active key.
    reader = EncryptedFileCredentialStore(store.path, keyring=ring)
    loaded = await reader.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert loaded is not None
    assert loaded.password == "alice-pw"
    with pytest.raises(CredentialKeyError, match="already active"):
        await reader.rotate(KEY_A)

    result = await reader.rotate(KEY_B)
    assert result["old_key_id"] == KEY_A.key_id
    assert result["new_key_id"] == KEY_B.key_id
    container = json.loads(store.path.read_text())
    assert container["key_id"] == KEY_B.key_id
    assert all(
        blob["key_id"] == KEY_B.key_id
        for blob in container["records"].values()
    )

    new_only = EncryptedFileCredentialStore(
        store.path, keyring=CredentialKeyRing(KEY_B)
    )
    loaded = await new_only.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert loaded is not None
    assert loaded.password == "alice-pw"


@pytest.mark.anyio
async def test_rotation_and_delete_preserve_high_water_counters(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    await store.save(make_record("alice"))
    await store.save(make_record("bob"))
    await store.rotate(KEY_B)

    container = json.loads(store.path.read_text())
    assert container["generation_counter"] == 2
    assert container["version_counter"] == 2

    await store.save(make_record("carol"))
    carol = await store.load_stored(
        issuer=ISSUER, subject="carol", api_instance=API
    )
    assert carol is not None
    assert (carol.generation, carol.version) == (3, 3)

    assert await store.delete(
        issuer=ISSUER, subject="carol", api_instance=API
    )
    container = json.loads(store.path.read_text())
    assert container["generation_counter"] == 3
    assert container["version_counter"] == 3
    assert len(container["records"]) == 2

    # Removing the final record must not reset the non-reusable counters.
    assert await store.delete(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert await store.delete(
        issuer=ISSUER, subject="bob", api_instance=API
    )
    container = json.loads(store.path.read_text())
    assert container["records"] == {}
    assert container["generation_counter"] == 3
    assert container["version_counter"] == 3

    await store.save(make_record("dave"))
    dave = await store.load_stored(
        issuer=ISSUER, subject="dave", api_instance=API
    )
    assert dave is not None
    assert (dave.generation, dave.version) == (4, 4)


@pytest.mark.anyio
async def test_idle_old_client_evicted_and_other_user_untouched(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    for subject, access, refresh in (
        ("alice", "alice-a1", "alice-r1"),
        ("bob", "bob-a1", "bob-r1"),
    ):
        await store.save(
            CredentialRecord(
                issuer=ISSUER,
                subject=subject,
                api_instance=API,
                access_token=access,
                refresh_token=refresh,
            ),
            credential_type="token",
        )
    alice = await store.load_stored(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    bob = await store.load_stored(
        issuer=ISSUER, subject="bob", api_instance=API
    )
    assert alice is not None and bob is not None

    pool = ClientPool(max_clients=4)
    alice_client, bob_client = FakeClient("alice"), FakeClient("bob")
    alice_checkout = await pool.get(
        PoolKey(None, UserId(ISSUER, "alice"), alice.version),
        lambda: alice_client,
    )
    bob_checkout = await pool.get(
        PoolKey(None, UserId(ISSUER, "bob"), bob.version),
        lambda: bob_client,
    )
    await pool.release(alice_checkout)
    await pool.release(bob_checkout)

    sink = CredentialTokenSinkFactory(store, pool)(alice.to_record())
    assert sink is not None
    new_version = await sink(
        TokenUpdate(
            access_token="alice-a2", refresh_token="alice-r2"
        )
    )
    assert new_version == 3
    # Idle old-version clients are closed immediately; another user's client
    # and record are untouched.
    assert alice_client.closed == 1
    assert bob_client.closed == 0
    assert pool.keys() == (
        PoolKey(None, UserId(ISSUER, "bob"), bob.version),
    )

    alice_after = await store.load_stored(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    bob_after = await store.load_stored(
        issuer=ISSUER, subject="bob", api_instance=API
    )
    assert alice_after is not None
    assert (alice_after.version, alice_after.access_token) == (
        3,
        "alice-a2",
    )
    assert alice_after.refresh_token == "alice-r2"
    assert bob_after is not None
    assert (bob_after.version, bob_after.access_token) == (2, "bob-a1")
    assert bob_after.refresh_token == "bob-r1"
    await pool.aclose()


@pytest.mark.anyio
async def test_cross_process_lock_blocks_mutations(tmp_path: Path) -> None:
    if os.name == "nt":
        pytest.skip("POSIX flock semantics require POSIX")
    store = make_store(tmp_path)
    await store.save(make_record("alice"))
    ready = tmp_path / "lock-ready"
    script = textwrap.dedent(
        f"""
        import fcntl
        import os
        import time
        from pathlib import Path

        fd = os.open(
            {str(store.lock_path)!r}, os.O_RDWR | os.O_CREAT, 0o600
        )
        fcntl.flock(fd, fcntl.LOCK_EX)
        Path({str(ready)!r}).write_text("ready", encoding="utf-8")
        time.sleep(30)
        """
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        for _ in range(200):
            if ready.exists():
                break
            if process.poll() is not None:
                stdout, stderr = process.communicate()
                raise AssertionError(stderr or stdout)
            await asyncio.sleep(0.025)
        assert ready.exists(), "child did not acquire the store lock"

        blocked = EncryptedFileCredentialStore(
            store.path,
            keyring=CredentialKeyRing(KEY_A),
            lock_timeout=0.2,
        )
        with pytest.raises(CredentialStoreLockedError):
            await blocked.update_tokens(
                issuer=ISSUER,
                subject="alice",
                api_instance=API,
                update=TokenUpdate(access_token="blocked"),
            )
        loaded = await store.load(
            issuer=ISSUER, subject="alice", api_instance=API
        )
        assert loaded is not None
        assert loaded.version == 1
        assert loaded.password == "s3cret-password"
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


@pytest.mark.anyio
async def test_concurrent_saves_do_not_lose_records(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)

    async def save(index: int) -> None:
        await store.save(
            make_record(f"user{index}", password=f"pw-{index}")
        )

    await asyncio.gather(*(save(index) for index in range(20)))
    metadata = await store.list_metadata()
    assert len(metadata) == 20
    for index in range(20):
        loaded = await store.load(
            issuer=ISSUER,
            subject=f"user{index}",
            api_instance=API,
        )
        assert loaded is not None
        assert loaded.password == f"pw-{index}"
    container = json.loads(store.path.read_text())
    assert container["generation_counter"] == 20
    assert container["version_counter"] == 20
    assert len(container["records"]) == 20


def test_key_file_raw_missing_and_malformed(tmp_path: Path) -> None:
    if os.name == "nt":
        pytest.skip("POSIX mode bits are not available on Windows")
    with pytest.raises(CredentialKeyError, match="does not exist"):
        load_key_from_file(tmp_path / "missing-key")

    raw = tmp_path / "raw-key"
    raw.write_bytes(KEY_B.material)
    raw.chmod(0o600)
    assert load_key_from_file(raw).key_id == KEY_B.key_id

    short = tmp_path / "short-key"
    short.write_bytes(b"\x01" * 31)
    short.chmod(0o600)
    with pytest.raises(CredentialKeyError):
        load_key_from_file(short)

    malformed = tmp_path / "malformed-key"
    malformed.write_text(
        base64.b64encode(KEY_A.material).decode("ascii") + "!"
    )
    malformed.chmod(0o600)
    with pytest.raises(CredentialKeyError, match="base64"):
        load_key_from_file(malformed)


@pytest.mark.anyio
async def test_check_and_list_fail_closed_with_wrong_key(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    await store.save(make_record("alice"))
    status = await store.check()
    assert status["ok"] is True
    assert status["exists"] is True
    assert status["records"] == 1
    assert status["key_id"] == KEY_A.key_id

    wrong = EncryptedFileCredentialStore(
        store.path, keyring=CredentialKeyRing(KEY_B)
    )
    wrong_status = await wrong.check()
    assert wrong_status["ok"] is False
    assert wrong_status["error"] == "CredentialKeyError"
    assert KEY_B.material.hex() not in json.dumps(wrong_status)
    with pytest.raises(CredentialKeyError):
        await wrong.list_metadata()

    empty = make_store(tmp_path, name="empty.json")
    empty_status = await empty.check()
    assert empty_status["ok"] is True
    assert empty_status["exists"] is False
    assert empty_status["records"] == 0


@pytest.mark.anyio
async def test_token_sink_factory_disabled_returns_none(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    pool = ClientPool(max_clients=2)
    factory = CredentialTokenSinkFactory(
        store, pool, write_back_enabled=False
    )
    assert factory(make_record()) is None
    await pool.aclose()


@pytest.mark.anyio
async def test_provider_skips_unhealthy_record(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.save(make_record("alice"))
    await store.mark_unhealthy(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    provider = CredentialStoreProvider(store)
    assert (
        await provider.load(
            issuer=ISSUER, subject="alice", api_instance=API
        )
        is None
    )


def test_default_store_path_is_global_and_overridable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(CREDENTIAL_STORE_ENV, raising=False)
    monkeypatch.setenv("GRAMPS_MCP_DATA_DIR", str(tmp_path / "data"))
    assert default_credential_store_path() == (
        tmp_path / "data" / "credentials" / "credentials.json"
    )

    custom = tmp_path / "custom" / "store.json"
    monkeypatch.setenv(CREDENTIAL_STORE_ENV, str(custom))
    assert default_credential_store_path() == custom
    assert EncryptedFileCredentialStore().path == custom


@pytest.mark.anyio
async def test_exception_text_does_not_expose_secrets(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = make_store(tmp_path)
    secret = "exception-secret-marker"
    await store.save(make_record("alice", password=secret))
    container = json.loads(store.path.read_text())
    record_id = next(iter(container["records"]))
    container["records"][record_id]["nonce"] = base64.b64encode(
        b"x"
    ).decode("ascii")
    store.path.write_text(json.dumps(container))

    with caplog.at_level(logging.WARNING, logger="gramps_mcp.credentials"):
        with pytest.raises(CredentialDecryptionError) as caught:
            await store.load(
                issuer=ISSUER, subject="alice", api_instance=API
            )
    assert secret not in str(caught.value)
    assert secret not in caplog.text

    wrong = EncryptedFileCredentialStore(
        store.path, keyring=CredentialKeyRing(KEY_B)
    )
    with pytest.raises(CredentialKeyError) as caught_key:
        await wrong.load(
            issuer=ISSUER, subject="alice", api_instance=API
        )
    rendered = str(caught_key.value)
    assert KEY_A.material.hex() not in rendered
    assert base64.b64encode(KEY_A.material).decode("ascii") not in rendered


@pytest.mark.anyio
async def test_resolver_refresh_write_back_failure_fails_closed(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    await store.save(
        CredentialRecord(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            access_token="old-access",
            refresh_token="old-refresh",
        ),
        credential_type="token",
    )
    pool = ClientPool(max_clients=4)
    sink_factory = CredentialTokenSinkFactory(store, pool)

    async def failing_update(**_kwargs: Any) -> int:
        raise OSError("simulated write failure")

    store.update_tokens = failing_update  # type: ignore[method-assign]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/token/refresh/":
            return httpx.Response(
                200,
                json={
                    "access_token": "new-access",
                    "refresh_token": "new-refresh",
                },
            )
        return httpx.Response(404, json={"message": "missing"})

    transport = httpx.MockTransport(handler)

    def client_factory(
        user_settings: Settings, credentials: CredentialRecord
    ) -> GrampsClient:
        return GrampsClient(
            user_settings,
            transport=transport,
            token_sink=sink_factory(credentials),
        )

    async def tree_resolver(client: Any, _settings: Settings) -> str:
        await client._set_access_token(None)
        await client._token()
        return "tree-1"

    resolver = IdentityResolver(
        settings=make_settings(tmp_path),
        identity=IdentityConfig(mode="per-user"),
        pool=pool,
        credential_provider=store,
        token_sink_factory=sink_factory,
        client_factory=client_factory,
        tree_resolver=tree_resolver,
    )
    from mcp.server.auth.provider import AccessToken

    token = AccessToken(
        token="token",
        client_id="client",
        scopes=["gramps"],
        subject="alice",
        claims={"auth_method": "jwt", "iss": ISSUER, "sub": "alice"},
    )
    with pytest.raises(CredentialWriteBackError):
        await resolver.resolve(token)

    # The failed write-back retired the stale client, marked the record
    # unhealthy, and did not fall back to service credentials.
    assert pool.keys() == ()
    assert (
        await store.load(
            issuer=ISSUER, subject="alice", api_instance=API
        )
        is None
    )
    metadata = await store.list_metadata()
    assert metadata[0]["healthy"] is False
    await pool.aclose()

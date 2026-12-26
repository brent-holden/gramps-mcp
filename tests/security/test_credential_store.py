from __future__ import annotations

import base64
import io
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from gramps_mcp.config import Settings
from gramps_mcp.credentials import (
    CREDENTIAL_KEY_ENV,
    CREDENTIAL_STORE_ENV,
    CredentialDecryptionError,
    CredentialKey,
    CredentialKeyError,
    CredentialKeyRing,
    CredentialStoreError,
    EncryptedFileCredentialStore,
    load_key_from_file,
    write_key_file,
)
from gramps_mcp.credentials_cli import main as credentials_cli
from gramps_mcp.doctor import _credential_status
from gramps_mcp.identity import CredentialRecord, TokenUpdate

KEY = CredentialKey.from_bytes(bytes(range(32)))
API = "https://gramps.example.com"
ISSUER = "https://idp.example.com"


def _store(tmp_path: Path) -> EncryptedFileCredentialStore:
    return EncryptedFileCredentialStore(
        tmp_path / "credentials.json", keyring=CredentialKeyRing(KEY)
    )


def _record(subject: str = "alice", **secrets: Any) -> CredentialRecord:
    return CredentialRecord(
        issuer=ISSUER,
        subject=subject,
        api_instance=API,
        username=f"{subject}-gramps",
        password=secrets.get("password", "s3cret-password"),
        access_token=secrets.get("access_token"),
        refresh_token=secrets.get("refresh_token"),
        tree_id=secrets.get("tree_id"),
    )


def test_cli_never_echoes_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    store = _store(tmp_path)
    monkeypatch.setenv(
        CREDENTIAL_KEY_ENV, base64.b64encode(KEY.material).decode()
    )
    monkeypatch.setenv(CREDENTIAL_STORE_ENV, str(store.path))
    monkeypatch.setenv("ALICE_PASSWORD", "s3cret-password")
    monkeypatch.setenv("ALICE_ACCESS", "access-token-value")
    monkeypatch.setenv("ALICE_REFRESH", "refresh-token-value")

    assert (
        credentials_cli(
            [
                "set",
                "--issuer",
                ISSUER,
                "--subject",
                "alice",
                "--api-instance",
                API,
                "--username",
                "alice-gramps",
                "--password-env",
                "ALICE_PASSWORD",
                "--access-token-env",
                "ALICE_ACCESS",
                "--refresh-token-env",
                "ALICE_REFRESH",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    for secret in (
        "s3cret-password",
        "access-token-value",
        "refresh-token-value",
    ):
        assert secret not in out

    assert credentials_cli(["list"]) == 0
    out = capsys.readouterr().out
    assert "s3cret-password" not in out
    assert "access-token-value" not in out
    assert "refresh-token-value" not in out
    assert "alice" in out

    assert credentials_cli(["check"]) == 0
    out = capsys.readouterr().out
    assert "s3cret-password" not in out
    assert '"ok": true' in out


@pytest.mark.anyio
async def test_doctor_reports_store_without_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    await store.save(_record(password="doctor-secret-password"))
    monkeypatch.setenv(
        CREDENTIAL_KEY_ENV, base64.b64encode(KEY.material).decode()
    )
    settings = Settings(
        api_url=API,
        credential_store_path=store.path,
    )
    status = await _credential_status(settings)
    rendered = json.dumps(status)
    assert status["ok"] is True
    assert status["records"] == 1
    assert "doctor-secret-password" not in rendered


def test_cli_rotate_never_prints_key_material(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    store = _store(tmp_path)
    monkeypatch.setenv(
        CREDENTIAL_KEY_ENV, base64.b64encode(KEY.material).decode()
    )
    monkeypatch.setenv(CREDENTIAL_STORE_ENV, str(store.path))
    monkeypatch.setenv("ALICE_PASSWORD", "s3cret-password")
    assert (
        credentials_cli(
            [
                "set",
                "--issuer",
                ISSUER,
                "--subject",
                "alice",
                "--api-instance",
                API,
                "--username",
                "alice-gramps",
                "--password-env",
                "ALICE_PASSWORD",
            ]
        )
        == 0
    )
    capsys.readouterr()
    new_key_file = tmp_path / "new-key"
    assert (
        credentials_cli(
            ["rotate", "--generate-key-file", str(new_key_file)]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert new_key_file.read_text().strip() not in out
    assert "new_key_id" in out
    if os.name != "nt":
        assert (new_key_file.stat().st_mode & 0o777) == 0o600

    from gramps_mcp.credentials import load_key_from_file

    new_key = load_key_from_file(new_key_file)
    assert new_key.key_id in out
    rotated = EncryptedFileCredentialStore(
        store.path, keyring=CredentialKeyRing(new_key)
    )
    import anyio

    loaded = anyio.run(
        _load,
        rotated,
        ISSUER,
        "alice",
        API,
    )
    assert loaded is not None
    assert loaded.password == "s3cret-password"


async def _load(
    store: EncryptedFileCredentialStore,
    issuer: str,
    subject: str,
    api_instance: str,
) -> Any:
    return await store.load(
        issuer=issuer, subject=subject, api_instance=api_instance
    )


@pytest.mark.anyio
async def test_rotation_logs_only_non_secret_metadata(
    tmp_path: Path, caplog: Any
) -> None:
    store = _store(tmp_path)
    await store.save(_record(password="log-secret-password"))
    with caplog.at_level(logging.INFO, logger="gramps_mcp.credentials"):
        await store.rotate(CredentialKey.from_bytes(bytes(range(31, -1, -1))))
    assert "credential store rotated" in caplog.text
    assert "log-secret-password" not in caplog.text
    assert KEY.material.hex() not in caplog.text


def test_key_file_must_be_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    if os.name == "nt":
        pytest.skip("POSIX mode bits are not available on Windows")
    key_file = tmp_path / "key"
    key_file.write_text(base64.b64encode(KEY.material).decode())
    key_file.chmod(0o644)
    monkeypatch.setenv("GRAMPS_MCP_CREDENTIAL_KEY_FILE", str(key_file))
    monkeypatch.delenv(CREDENTIAL_KEY_ENV, raising=False)
    assert credentials_cli(["check"]) == 1
    out = capsys.readouterr().out
    assert "group/other" in out
    assert KEY.material.hex() not in out

def test_cli_check_fails_on_broad_store_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    if os.name == "nt":
        pytest.skip("POSIX mode bits are not available on Windows")
    store = _store(tmp_path)
    monkeypatch.setenv(
        CREDENTIAL_KEY_ENV, base64.b64encode(KEY.material).decode()
    )
    monkeypatch.setenv(CREDENTIAL_STORE_ENV, str(store.path))
    monkeypatch.setenv("ALICE_PASSWORD", "s3cret-password")
    assert (
        credentials_cli(
            [
                "set",
                "--issuer",
                ISSUER,
                "--subject",
                "alice",
                "--api-instance",
                API,
                "--username",
                "alice-gramps",
                "--password-env",
                "ALICE_PASSWORD",
            ]
        )
        == 0
    )
    capsys.readouterr()
    store.path.chmod(0o644)
    assert credentials_cli(["check"]) == 1
    out = capsys.readouterr().out
    assert '"ok": false' in out
    assert "chmod 600" in out


async def _save_record(store: EncryptedFileCredentialStore) -> None:
    await store.save(_record())


async def _load_record(store: EncryptedFileCredentialStore) -> Any:
    return await store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )


@pytest.mark.skipif(
    os.name != "nt", reason="Windows ACL semantics require Windows"
)
def test_windows_acl_rejects_broad_key_and_store(tmp_path: Path) -> None:
    import subprocess

    import anyio

    key_file = tmp_path / "key"
    write_key_file(key_file, KEY.material)
    subprocess.run(
        ["icacls", str(key_file), "/grant", "*S-1-1-0:(R)"],
        check=True,
        capture_output=True,
    )
    with pytest.raises(CredentialKeyError):
        load_key_from_file(key_file)

    store = EncryptedFileCredentialStore(
        tmp_path / "store" / "credentials.json",
        keyring=CredentialKeyRing(KEY),
    )
    anyio.run(_save_record, store)
    subprocess.run(
        ["icacls", str(store.path), "/grant", "*S-1-1-0:(R)"],
        check=True,
        capture_output=True,
    )
    with pytest.raises(CredentialStoreError):
        anyio.run(_load_record, store)

    subprocess.run(
        [
            "icacls",
            str(store.path.parent),
            "/grant",
            "*S-1-1-0:(OI)(CI)(RX)",
        ],
        check=True,
        capture_output=True,
    )
    with pytest.raises(CredentialStoreError):
        anyio.run(_load_record, store)


@pytest.mark.skipif(
    os.name != "nt", reason="Windows ACL semantics require Windows"
)
def test_windows_conditional_allow_ace_is_rejected(tmp_path: Path) -> None:
    import csv
    import subprocess

    key_file = tmp_path / "key"
    write_key_file(key_file, KEY.material)
    result = subprocess.run(
        ["whoami", "/user", "/fo", "csv", "/nh"],
        check=True,
        capture_output=True,
        text=True,
    )
    sid = next(csv.reader([result.stdout.strip().splitlines()[0]]))[-1]
    sddl = (
        f"D:(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;{sid})"
        '(XA;;FR;;;WD;(@User.Title=="x"))'
    )
    script = (
        "$a=Get-Acl -LiteralPath $args[0]; "
        "$a.SetSecurityDescriptorSddlForm($args[1]); "
        "Set-Acl -LiteralPath $args[0] -AclObject $a"
    )
    subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            script,
            str(key_file),
            sddl,
        ],
        check=True,
        capture_output=True,
    )
    with pytest.raises(CredentialKeyError):
        load_key_from_file(key_file)


def test_cli_secret_file_and_stdin_never_echo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    store = _store(tmp_path)
    monkeypatch.setenv(
        CREDENTIAL_KEY_ENV, base64.b64encode(KEY.material).decode()
    )
    monkeypatch.setenv(CREDENTIAL_STORE_ENV, str(store.path))
    access_file = tmp_path / "access-token"
    access_file.write_text("file-access-marker\n")
    refresh_file = tmp_path / "refresh-token"
    refresh_file.write_text("file-refresh-marker\r\n")

    assert (
        credentials_cli(
            [
                "set",
                "--issuer",
                ISSUER,
                "--subject",
                "alice",
                "--api-instance",
                API,
                "--credential-type",
                "token",
                "--access-token-file",
                str(access_file),
                "--refresh-token-file",
                str(refresh_file),
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "file-access-marker" not in out
    assert "file-refresh-marker" not in out

    monkeypatch.setattr(
        sys, "stdin", io.StringIO("stdin-access-marker\n")
    )
    assert (
        credentials_cli(
            [
                "set",
                "--issuer",
                ISSUER,
                "--subject",
                "bob",
                "--api-instance",
                API,
                "--credential-type",
                "token",
                "--access-token-stdin",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "stdin-access-marker" not in out

    assert credentials_cli(["list"]) == 0
    out = capsys.readouterr().out
    for marker in (
        "file-access-marker",
        "file-refresh-marker",
        "stdin-access-marker",
    ):
        assert marker not in out


def test_cli_unexpected_exception_prints_only_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    store = _store(tmp_path)
    monkeypatch.setenv(
        CREDENTIAL_KEY_ENV, base64.b64encode(KEY.material).decode()
    )
    monkeypatch.setenv(CREDENTIAL_STORE_ENV, str(store.path))
    monkeypatch.setenv("ALICE_PASSWORD", "s3cret-password")

    async def fail_save(
        _self: Any, _record: Any, *, credential_type: str | None = None
    ) -> int:
        raise RuntimeError("super-secret-marker")

    monkeypatch.setattr(
        EncryptedFileCredentialStore, "save", fail_save
    )
    assert (
        credentials_cli(
            [
                "set",
                "--issuer",
                ISSUER,
                "--subject",
                "alice",
                "--api-instance",
                API,
                "--username",
                "alice-gramps",
                "--password-env",
                "ALICE_PASSWORD",
            ]
        )
        == 1
    )
    out = capsys.readouterr().out
    assert "RuntimeError" in out
    assert "super-secret-marker" not in out
    assert "s3cret-password" not in out


@pytest.mark.anyio
async def test_doctor_malformed_key_does_not_echo_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    await store.save(_record(password="doctor-secret-password"))
    marker = "MALFORMED-KEY-SECRET-MARKER!"
    monkeypatch.setenv(CREDENTIAL_KEY_ENV, marker)
    settings = Settings(
        api_url=API,
        credential_store_path=store.path,
    )
    status = await _credential_status(settings)
    rendered = json.dumps(status)
    assert status["ok"] is False
    assert status["configured"] is False
    assert marker not in rendered
    assert "doctor-secret-password" not in rendered


def test_cli_rotate_new_key_env_never_prints_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    store = _store(tmp_path)
    monkeypatch.setenv(
        CREDENTIAL_KEY_ENV, base64.b64encode(KEY.material).decode()
    )
    monkeypatch.setenv(CREDENTIAL_STORE_ENV, str(store.path))
    monkeypatch.setenv("ALICE_PASSWORD", "s3cret-password")
    assert (
        credentials_cli(
            [
                "set",
                "--issuer",
                ISSUER,
                "--subject",
                "alice",
                "--api-instance",
                API,
                "--username",
                "alice-gramps",
                "--password-env",
                "ALICE_PASSWORD",
            ]
        )
        == 0
    )
    capsys.readouterr()

    new_material = bytes(reversed(range(32)))
    encoded = base64.b64encode(new_material).decode("ascii")
    monkeypatch.setenv("NEW_CREDENTIAL_KEY", encoded)
    assert (
        credentials_cli(
            ["rotate", "--new-key-env", "NEW_CREDENTIAL_KEY"]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert encoded not in out
    new_key = CredentialKey.from_bytes(new_material)
    assert new_key.key_id in out

    rotated = EncryptedFileCredentialStore(
        store.path, keyring=CredentialKeyRing(new_key)
    )
    import anyio

    loaded = anyio.run(_load, rotated, ISSUER, "alice", API)
    assert loaded is not None
    assert loaded.password == "s3cret-password"


@pytest.mark.anyio
async def test_whole_file_restore_replays_previous_generation(
    tmp_path: Path,
) -> None:
    """Document the current whole-file rollback limitation.

    The generation/version high-water counters live in the same JSON container
    as the records.  Restoring an older complete file therefore restores its
    counters and valid ciphertext; a fresh store instance (a restart) accepts
    the replayed credential.  This test intentionally asserts the current
    behavior so an external anti-rollback mechanism cannot be added without
    updating the threat model and this regression.
    """

    store = _store(tmp_path)
    await store.save(
        _record(
            password="old-password",
            access_token="old-access",
            refresh_token="old-refresh",
        )
    )
    original_bytes = store.path.read_bytes()
    original = await store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert original is not None

    new_version = await store.update_tokens(
        issuer=ISSUER,
        subject="alice",
        api_instance=API,
        update=TokenUpdate(
            access_token="new-access",
            refresh_token="new-refresh",
        ),
        expected_generation=original.generation,
    )
    current = await store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert current is not None
    assert new_version > original.version
    assert current.access_token == "new-access"

    # An attacker with write access restores the complete older file.  The
    # store has no external anchor, so the replay is not detected.
    store.path.write_bytes(original_bytes)
    replayed = await _store(tmp_path).load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert replayed is not None
    assert replayed.version == original.version
    assert replayed.generation == original.generation
    assert replayed.password == "old-password"
    assert replayed.access_token == "old-access"
    assert replayed.refresh_token == "old-refresh"


@pytest.mark.anyio
async def test_tampered_ciphertext_is_rejected_without_secret_echo(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    await store.save(_record(password="tamper-secret-password"))
    container = json.loads(store.path.read_text())
    record_id = next(iter(container["records"]))
    blob = container["records"][record_id]
    ciphertext = bytearray(base64.b64decode(blob["ciphertext"]))
    ciphertext[0] ^= 0x01
    blob["ciphertext"] = base64.b64encode(ciphertext).decode("ascii")
    store.path.write_text(json.dumps(container))

    with pytest.raises(CredentialDecryptionError) as caught:
        await store.load(issuer=ISSUER, subject="alice", api_instance=API)
    assert "tamper-secret-password" not in str(caught.value)


@pytest.mark.anyio
async def test_truncated_store_fails_closed_without_backup(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    await store.save(_record(password="truncate-secret-password"))
    store.path.write_bytes(b'{"schema_version":1,"records":')

    with pytest.raises(CredentialStoreError) as caught:
        await store.load(issuer=ISSUER, subject="alice", api_instance=API)
    assert "truncate-secret-password" not in str(caught.value)


@pytest.mark.anyio
async def test_atomic_write_replaces_symlink_instead_of_target(
    tmp_path: Path,
) -> None:
    """A store-path symlink must not redirect an atomic write to its target."""

    if os.name == "nt":
        pytest.skip("symlink creation requires elevated Windows privileges")
    target = tmp_path / "target.json"
    target_store = EncryptedFileCredentialStore(
        target, keyring=CredentialKeyRing(KEY)
    )
    await target_store.save(_record(subject="bob", password="target-password"))
    target_bytes = target.read_bytes()
    store_dir = tmp_path / "store"
    store_dir.mkdir(mode=0o700)
    link = store_dir / "credentials.json"
    link.symlink_to(target)
    store = EncryptedFileCredentialStore(
        link, keyring=CredentialKeyRing(KEY)
    )

    await store.save(_record(password="symlink-secret-password"))

    # The atomic rename replaces the symlink itself; the link target is not
    # truncated or rewritten through the link.
    assert target.read_bytes() == target_bytes
    assert not link.is_symlink()
    loaded = await store.load(
        issuer=ISSUER, subject="alice", api_instance=API
    )
    assert loaded is not None
    assert loaded.password == "symlink-secret-password"
    target_loaded = await target_store.load(
        issuer=ISSUER, subject="bob", api_instance=API
    )
    assert target_loaded is not None
    assert target_loaded.password == "target-password"

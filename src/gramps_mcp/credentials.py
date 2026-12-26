"""Encrypted per-user Gramps credential storage.

The store is global and lives outside tenant roots, so a credential can be
resolved before tenant paths exist.  Records are keyed by
``(issuer, subject, Gramps API instance)`` and sealed with AES-256-GCM.  The
credential ciphertext's associated data is the canonical record key plus the
schema version, so ciphertext cannot be swapped between users.  Identity
metadata is sealed separately under the record id, which keeps the on-disk
file free of plaintext credentials and user identifiers.

Keys come from ``GRAMPS_MCP_CREDENTIAL_KEY`` (base64, 32 bytes) or
``GRAMPS_MCP_CREDENTIAL_KEY_FILE`` (POSIX mode 0600).  Missing, malformed, or
group/world-readable keys are refused.  On Windows the key file must have a
user-only ACL (no Everyone/Authenticated Users/Users access).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import os
import re
import stat
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Protocol, cast

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .identity import (
    CredentialRecord,
    IdentityResolutionError,
    TokenUpdate,
    UserId,
    normalize_api_instance,
)

logger = logging.getLogger(__name__)

CREDENTIAL_SCHEMA_VERSION = 1
CREDENTIAL_STORE_ENV = "GRAMPS_MCP_CREDENTIAL_STORE"
CREDENTIAL_KEY_ENV = "GRAMPS_MCP_CREDENTIAL_KEY"
CREDENTIAL_KEY_FILE_ENV = "GRAMPS_MCP_CREDENTIAL_KEY_FILE"
CREDENTIAL_WRITE_BACK_ENV = "GRAMPS_MCP_CREDENTIAL_WRITE_BACK"
CREDENTIAL_TYPES = frozenset({"username_password", "token"})
_KEY_BYTES = 32
_NONCE_BYTES = 12
_LOCK_TIMEOUT = 30.0


class CredentialStoreError(RuntimeError):
    """Base class for fail-closed credential-store errors."""


class CredentialKeyError(CredentialStoreError):
    """The credential encryption key is missing, malformed, or unavailable."""


class CredentialDecryptionError(CredentialStoreError):
    """A credential record failed authentication or decoding."""


class CredentialStoreUnsupportedError(CredentialStoreError):
    """A valid store uses a schema this software cannot safely mutate."""


class CredentialStoreLockedError(CredentialStoreError):
    """The cross-process credential-store lock could not be acquired."""


class CredentialWriteBackDisabledError(
    CredentialStoreError, IdentityResolutionError
):
    """A token credential requires write-back, which is disabled."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _b64encode(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def _b64decode(value: Any, label: str) -> bytes:
    if not isinstance(value, str) or not value:
        raise CredentialDecryptionError(
            f"credential record {label} is missing"
        )
    try:
        return base64.b64decode(value.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise CredentialDecryptionError(
            f"credential record {label} is not valid base64"
        ) from exc


def _decode_key_material(value: str) -> bytes:
    compact = "".join(value.split())
    if not compact:
        raise CredentialKeyError("credential key is empty")
    raw: bytes | None = None
    try:
        encoded = compact.encode("ascii")
    except UnicodeEncodeError as exc:
        raise CredentialKeyError(
            "credential key is not valid base64"
        ) from exc
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        try:
            raw = base64.b64decode(
                encoded, altchars=b"-_", validate=True
            )
        except (binascii.Error, ValueError) as exc:
            raise CredentialKeyError(
                "credential key is not valid base64"
            ) from exc
    if len(raw) != _KEY_BYTES:
        raise CredentialKeyError(
            "credential key must decode to exactly 32 bytes"
        )
    return raw


def _key_id_for(material: bytes) -> str:
    digest = hashlib.sha256(
        b"gramps-mcp-credential-key\x00" + material
    ).hexdigest()
    return f"k1-{digest[:24]}"


@dataclass(frozen=True, slots=True)
class CredentialKey:
    """One data-encryption key.  Material is excluded from repr/logs."""

    key_id: str
    material: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if len(self.material) != _KEY_BYTES:
            raise CredentialKeyError(
                "credential key must be exactly 32 bytes"
            )
        expected = _key_id_for(self.material)
        if self.key_id != expected:
            raise CredentialKeyError("credential key id does not match")

    @classmethod
    def from_bytes(cls, material: bytes) -> CredentialKey:
        if len(material) != _KEY_BYTES:
            raise CredentialKeyError(
                "credential key must be exactly 32 bytes"
            )
        return cls(key_id=_key_id_for(material), material=bytes(material))

    def __repr__(self) -> str:
        return f"CredentialKey(key_id={self.key_id!r})"


class CredentialKeyRing:
    """Active encryption key plus optional decrypt-only keys."""

    def __init__(
        self, active: CredentialKey, *decrypt_only: CredentialKey
    ) -> None:
        self._active = active
        self._keys: dict[str, CredentialKey] = {active.key_id: active}
        for key in decrypt_only:
            self._keys.setdefault(key.key_id, key)

    @property
    def active(self) -> CredentialKey:
        return self._active

    @property
    def key_ids(self) -> tuple[str, ...]:
        return tuple(self._keys)

    def key_for(self, key_id: Any) -> CredentialKey | None:
        if not isinstance(key_id, str):
            return None
        return self._keys.get(key_id)

    def with_active(self, active: CredentialKey) -> CredentialKeyRing:
        return CredentialKeyRing(active, *self._keys.values())

    def __repr__(self) -> str:
        return (
            "CredentialKeyRing("
            f"active={self._active.key_id!r}, "
            f"key_ids={self.key_ids!r})"
        )


_WINDOWS_ALLOWED_SIDS = frozenset(
    {
        "S-1-5-18",  # Local SYSTEM
        "S-1-5-32-544",  # Built-in Administrators
    }
)
_SDDL_ALIAS_SIDS = {
    "SY": "S-1-5-18",
    "BA": "S-1-5-32-544",
}


def _windows_current_user_sid() -> str | None:
    """Return the current Windows user's SID, or None when unavailable."""

    import csv
    import subprocess

    try:
        result = subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        return None
    try:
        row = next(csv.reader([lines[0]]))
    except (csv.Error, StopIteration):
        return None
    if len(row) < 2:
        return None
    sid = row[-1].strip()
    return sid if sid.startswith("S-1-") else None


def _windows_security_sddl(path: Path) -> str | None:
    """Return the owner/DACL SDDL for ``path`` using PowerShell."""

    import subprocess

    script = "& { (Get-Acl -LiteralPath $args[0]).Sddl }"
    try:
        result = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                script,
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    sddl = result.stdout.strip()
    return sddl or None


def _windows_path_is_user_only(path: Path) -> bool:
    """Verify that ``path`` is owned by the current user and has no other
    non-SYSTEM/non-Administrator allow ACE.

    This checks the effective security descriptor, so named users,
    INTERACTIVE, ANONYMOUS LOGON, Everyone, Authenticated Users, and any other
    broad or unexpected principal are rejected, not just a fixed denylist.
    """

    current = _windows_current_user_sid()
    if current is None:
        return False
    sddl = _windows_security_sddl(path)
    if sddl is None:
        return False
    owner_match = re.search(r"O:(.*?)(?=G:|D:|S:|$)", sddl)
    if owner_match is None:
        return False
    owner = _SDDL_ALIAS_SIDS.get(
        owner_match.group(1), owner_match.group(1)
    )
    if owner != current:
        return False
    dacl_match = re.search(r"D:([^\r\n]*)", sddl)
    if dacl_match is None:
        return False
    allowed = {current, *_WINDOWS_ALLOWED_SIDS}
    for ace in re.findall(r"\(([^)]*)\)", dacl_match.group(1)):
        parts = ace.split(";")
        # XA/ZA are conditional allow ACEs.  Their trustee SID is field
        # 5; any condition follows it.  Treat conditional allows as grants
        # because the condition may be satisfiable by the caller.
        if len(parts) < 6 or parts[0] not in {
            "A",
            "OA",
            "XA",
            "ZA",
        }:
            continue
        sid = _SDDL_ALIAS_SIDS.get(parts[5], parts[5])
        if sid not in allowed:
            return False
    return True


def _check_key_file_permissions(path: Path) -> None:
    if os.name == "nt":
        if not _windows_path_is_user_only(path):
            raise CredentialKeyError(
                "credential key file must be owned by the current user "
                "and grant access only to that user, SYSTEM, or "
                "Administrators"
            )
        return
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except OSError as exc:
        raise CredentialKeyError(
            "credential key file cannot be inspected"
        ) from exc
    if mode & 0o077:
        raise CredentialKeyError(
            f"credential key file {path} is accessible by group/other "
            f"(mode {mode:o}); chmod 600 is required"
        )


def load_key_from_file(path: str | Path) -> CredentialKey:
    """Load one key from an explicit private key file."""

    selected = Path(path).expanduser()
    if not selected.is_file():
        raise CredentialKeyError(
            f"credential key file does not exist: {selected}"
        )
    _check_key_file_permissions(selected)
    try:
        data = selected.read_bytes()
    except OSError as exc:
        raise CredentialKeyError(
            "credential key file cannot be read"
        ) from exc
    if len(data) == _KEY_BYTES:
        return CredentialKey.from_bytes(data)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CredentialKeyError(
            "credential key file must contain 32 raw bytes or base64"
        ) from exc
    return CredentialKey.from_bytes(_decode_key_material(text))


def load_credential_key(
    *,
    env: Mapping[str, str] | None = None,
    key_file: str | Path | None = None,
) -> CredentialKey:
    """Load the active key from the environment or a private key file."""

    environ = os.environ if env is None else env
    env_value = (environ.get(CREDENTIAL_KEY_ENV) or "").strip()
    env_file = (environ.get(CREDENTIAL_KEY_FILE_ENV) or "").strip()
    selected_file = Path(key_file).expanduser() if key_file else None
    if selected_file is None and env_file:
        selected_file = Path(env_file).expanduser()
    if env_value and selected_file is not None:
        raise CredentialKeyError(
            f"configure only one of {CREDENTIAL_KEY_ENV} and "
            f"{CREDENTIAL_KEY_FILE_ENV}"
        )
    if env_value:
        return CredentialKey.from_bytes(_decode_key_material(env_value))
    if selected_file is None:
        raise CredentialKeyError(
            "no credential key is configured; set "
            f"{CREDENTIAL_KEY_ENV} or {CREDENTIAL_KEY_FILE_ENV}"
        )
    return load_key_from_file(selected_file)


def write_key_file(path: str | Path, material: bytes) -> CredentialKey:
    """Write a new key file atomically with private permissions."""

    key = CredentialKey.from_bytes(material)
    destination = Path(path).expanduser()
    if destination.exists():
        raise CredentialKeyError(
            f"refusing to overwrite existing key file: {destination}"
        )
    directory = destination.parent
    directory_existed = directory.exists()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "nt":
        if not _windows_path_is_user_only(directory):
            raise CredentialKeyError(
                "credential key directory must be owned by the current "
                "user and grant access only to that user, SYSTEM, or "
                "Administrators"
            )
    elif not directory_existed:
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
    payload = (_b64encode(key.material) + "\n").encode("ascii")
    _atomic_write_bytes(destination, payload)
    return key


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    directory = path.parent
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=directory
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name == "nt":
            if not _windows_path_is_user_only(Path(temporary)):
                raise CredentialStoreError(
                    "credential file must be owned by the current user "
                    "and grant access only to that user, SYSTEM, or "
                    "Administrators"
                )
        else:
            os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        _fsync_directory(directory)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _fsync_directory(directory: Path) -> None:
    if os.name == "nt":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(directory, flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def canonical_record_key(
    issuer: str, subject: str, api_instance: str
) -> bytes:
    """Return the canonical ``(issuer, subject, API instance)`` key."""

    payload = {
        "api_instance": normalize_api_instance(api_instance),
        "issuer": issuer.strip(),
        "schema_version": CREDENTIAL_SCHEMA_VERSION,
        "subject": subject.strip(),
    }
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _record_id(issuer: str, subject: str, api_instance: str) -> str:
    digest = hashlib.sha256(
        b"gramps-mcp-credential-record\x00"
        + canonical_record_key(issuer, subject, api_instance)
    ).hexdigest()
    return f"r1-{digest}"


def _meta_aad(record_id: str) -> bytes:
    return (
        b"gramps-mcp-credential-meta\x00"
        + record_id.encode("ascii")
        + b"\x00"
        + str(CREDENTIAL_SCHEMA_VERSION).encode("ascii")
    )


def _secret_aad(canonical_key: bytes) -> bytes:
    return (
        b"gramps-mcp-credential-secret\x00"
        + canonical_key
        + b"\x00"
        + str(CREDENTIAL_SCHEMA_VERSION).encode("ascii")
    )


@dataclass(slots=True)
class StoredCredential:
    """Decrypted credential record; secrets are excluded from repr."""

    issuer: str
    subject: str
    api_instance: str
    credential_type: str
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    access_token: str | None = field(default=None, repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    tree_id: str | None = None
    version: int = 1
    generation: int = 0
    key_id: str = ""
    schema_version: int = CREDENTIAL_SCHEMA_VERSION
    created_at: str = ""
    updated_at: str = ""
    healthy: bool = True

    def __repr__(self) -> str:
        return (
            "StoredCredential("
            f"issuer={self.issuer!r}, subject={self.subject!r}, "
            f"api_instance={self.api_instance!r}, "
            f"credential_type={self.credential_type!r}, "
            f"tree_id={self.tree_id!r}, version={self.version!r}, "
            f"healthy={self.healthy!r})"
        )

    def to_record(self) -> CredentialRecord:
        return CredentialRecord(
            issuer=self.issuer,
            subject=self.subject,
            api_instance=self.api_instance,
            username=self.username,
            password=self.password,
            access_token=self.access_token,
            refresh_token=self.refresh_token,
            tree_id=self.tree_id,
            version=self.version,
            generation=self.generation,
        )

    def meta_payload(self) -> dict[str, Any]:
        return {
            "api_instance": self.api_instance,
            "created_at": self.created_at,
            "credential_type": self.credential_type,
            "generation": self.generation,
            "healthy": self.healthy,
            "issuer": self.issuer,
            "key_id": self.key_id,
            "schema_version": self.schema_version,
            "subject": self.subject,
            "tree_id": self.tree_id,
            "updated_at": self.updated_at,
            "username": self.username,
            "version": self.version,
        }

    def secret_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if self.password is not None:
            payload["password"] = self.password
        if self.access_token is not None:
            payload["access_token"] = self.access_token
        if self.refresh_token is not None:
            payload["refresh_token"] = self.refresh_token
        return payload

    def metadata(self) -> dict[str, Any]:
        """Non-secret metadata for CLI/doctor/audit output."""

        return {
            "api_instance": self.api_instance,
            "created_at": self.created_at,
            "credential_type": self.credential_type,
            "generation": self.generation,
            "healthy": self.healthy,
            "issuer": self.issuer,
            "key_id": self.key_id,
            "schema_version": self.schema_version,
            "subject": self.subject,
            "tree_id": self.tree_id,
            "updated_at": self.updated_at,
            "username": self.username,
            "version": self.version,
        }

    @classmethod
    def from_payloads(
        cls, meta: Mapping[str, Any], secret: Mapping[str, Any]
    ) -> StoredCredential:
        if meta.get("schema_version") != CREDENTIAL_SCHEMA_VERSION:
            raise CredentialDecryptionError(
                "credential record schema version is unsupported"
            )
        credential_type = meta.get("credential_type")
        if credential_type not in CREDENTIAL_TYPES:
            raise CredentialDecryptionError(
                "credential record type is invalid"
            )
        issuer = meta.get("issuer")
        subject = meta.get("subject")
        api_instance = meta.get("api_instance")
        if not all(
            isinstance(value, str) and value.strip()
            for value in (issuer, subject, api_instance)
        ):
            raise CredentialDecryptionError(
                "credential record identity is invalid"
            )
        version = meta.get("version")
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            raise CredentialDecryptionError(
                "credential record version is invalid"
            )
        generation = meta.get("generation", 0)
        if (
            not isinstance(generation, int)
            or isinstance(generation, bool)
            or generation < 0
        ):
            raise CredentialDecryptionError(
                "credential record generation is invalid"
            )
        healthy = meta.get("healthy", True)
        if not isinstance(healthy, bool):
            raise CredentialDecryptionError(
                "credential record health is invalid"
            )
        username = meta.get("username")
        if username is not None and not isinstance(username, str):
            raise CredentialDecryptionError(
                "credential record username is invalid"
            )
        tree_id = meta.get("tree_id")
        if tree_id is not None and not isinstance(tree_id, str):
            raise CredentialDecryptionError(
                "credential record tree binding is invalid"
            )
        values: dict[str, str | None] = {}
        for name in ("password", "access_token", "refresh_token"):
            value = secret.get(name)
            if value is not None and not isinstance(value, str):
                raise CredentialDecryptionError(
                    "credential record secret material is invalid"
                )
            values[name] = value
        return cls(
            issuer=cast(str, issuer).strip(),
            subject=cast(str, subject).strip(),
            api_instance=normalize_api_instance(cast(str, api_instance)),
            credential_type=credential_type,
            username=username,
            password=values["password"],
            access_token=values["access_token"],
            refresh_token=values["refresh_token"],
            tree_id=tree_id,
            version=version,
            generation=generation,
            key_id=str(meta.get("key_id") or ""),
            schema_version=CREDENTIAL_SCHEMA_VERSION,
            created_at=str(meta.get("created_at") or ""),
            updated_at=str(meta.get("updated_at") or ""),
            healthy=healthy,
        )


class CredentialStore(Protocol):
    """Async per-user credential lookup and persistence."""

    async def load(
        self,
        *,
        issuer: str,
        subject: str,
        api_instance: str,
    ) -> CredentialRecord | None: ...

    async def save(
        self,
        record: CredentialRecord,
        *,
        credential_type: str | None = None,
    ) -> int: ...

    async def delete(
        self,
        *,
        issuer: str,
        subject: str,
        api_instance: str,
    ) -> bool: ...

    async def list_metadata(self) -> list[dict[str, Any]]: ...

    async def rotate(self, new_key: CredentialKey) -> dict[str, Any]: ...

    async def check(self) -> dict[str, Any]: ...


class EncryptedFileCredentialStore:
    """AES-256-GCM encrypted JSON credential store.

    Mutations hold an in-process async lock and a cross-process advisory lock
    around the complete read-modify-write-rename cycle.  Writes use a temporary
    file, fsync, atomic rename, and directory fsync.  POSIX directories are
    0700 and files are 0600.
    """

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        keyring: CredentialKeyRing | None = None,
        key: CredentialKey | None = None,
        lock_timeout: float = _LOCK_TIMEOUT,
    ) -> None:
        from .config import default_credential_store_path

        self.path = (
            Path(path).expanduser()
            if path is not None
            else default_credential_store_path()
        )
        if keyring is not None and key is not None:
            raise ValueError("pass either keyring or key, not both")
        self._keyring = keyring or (CredentialKeyRing(key) if key else None)
        self._lock_timeout = max(0.1, float(lock_timeout))
        self._mutation_lock = asyncio.Lock()
        self._record_locks: dict[str, asyncio.Lock] = {}
        self._record_locks_guard = asyncio.Lock()

    def __repr__(self) -> str:
        key_id = self._keyring.active.key_id if self._keyring else None
        return (
            "EncryptedFileCredentialStore("
            f"path={str(self.path)!r}, key_id={key_id!r})"
        )

    @classmethod
    def from_env(
        cls,
        path: str | Path | None = None,
        *,
        env: Mapping[str, str] | None = None,
        key_file: str | Path | None = None,
        lock_timeout: float = _LOCK_TIMEOUT,
    ) -> EncryptedFileCredentialStore:
        return cls(
            path,
            keyring=CredentialKeyRing(
                load_credential_key(env=env, key_file=key_file)
            ),
            lock_timeout=lock_timeout,
        )

    @property
    def keyring(self) -> CredentialKeyRing:
        if self._keyring is None:
            # Lazy convenience for direct users; the server uses from_env()
            # so configuration errors surface at lifespan startup.
            self._keyring = CredentialKeyRing(load_credential_key())
        return self._keyring

    @property
    def lock_path(self) -> Path:
        return self.path.with_name(self.path.name + ".lock")

    @property
    def backup_path(self) -> Path:
        return self.path.with_name(self.path.name + ".bak")

    def _check_store_permissions(self) -> None:
        """Fail closed when the store directory/file is not private."""

        if os.name == "nt":
            if not self.path.parent.exists():
                return
            if not _windows_path_is_user_only(self.path.parent):
                raise CredentialStoreError(
                    "credential store directory must be owned by the "
                    "current user and grant access only to that user, "
                    "SYSTEM, or Administrators"
                )
            if self.path.exists() and not _windows_path_is_user_only(
                self.path
            ):
                raise CredentialStoreError(
                    "credential store file must be owned by the current "
                    "user and grant access only to that user, SYSTEM, or "
                    "Administrators"
                )
            return
        try:
            directory_mode = stat.S_IMODE(
                self.path.parent.stat().st_mode
            )
        except FileNotFoundError:
            return
        except OSError as exc:
            raise CredentialStoreError(
                "credential store directory cannot be inspected"
            ) from exc
        if directory_mode & 0o077:
            raise CredentialStoreError(
                "credential store directory "
                f"{self.path.parent} is accessible by group/other "
                f"(mode {directory_mode:o}); chmod 700 is required"
            )
        try:
            file_mode = stat.S_IMODE(self.path.stat().st_mode)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise CredentialStoreError(
                "credential store file cannot be inspected"
            ) from exc
        if file_mode & 0o077:
            raise CredentialStoreError(
                f"credential store file {self.path} is accessible by "
                f"group/other (mode {file_mode:o}); chmod 600 is required"
            )

    def _ensure_directory(self) -> None:
        directory = self.path.parent
        existed = directory.exists()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt" and not existed:
            try:
                os.chmod(directory, 0o700)
            except OSError as exc:
                raise CredentialStoreError(
                    "credential store directory cannot be secured"
                ) from exc
        self._check_store_permissions()

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        self._ensure_directory()
        try:
            fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            raise CredentialStoreError(
                "credential store lock cannot be opened"
            ) from exc
        try:
            self._acquire_lock(fd)
            yield
        finally:
            try:
                self._release_lock(fd)
            finally:
                os.close(fd)

    def _acquire_lock(self, fd: int) -> None:
        deadline = time.monotonic() + self._lock_timeout
        if os.name == "nt":  # pragma: no cover - exercised on Windows
            import msvcrt

            locking = getattr(msvcrt, "locking")
            lock_nonblocking = getattr(msvcrt, "LK_NBLCK")
            os.lseek(fd, 0, os.SEEK_SET)
            if os.read(fd, 1) == b"":
                os.write(fd, b"\0")
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    locking(fd, lock_nonblocking, 1)
                    return
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise CredentialStoreLockedError(
                            "credential store is locked by another process"
                        ) from exc
                    time.sleep(0.05)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return
                except BlockingIOError as exc:
                    if time.monotonic() >= deadline:
                        raise CredentialStoreLockedError(
                            "credential store is locked by another process"
                        ) from exc
                    time.sleep(0.05)

    def _release_lock(self, fd: int) -> None:
        try:
            if os.name == "nt":  # pragma: no cover - exercised on Windows
                import msvcrt

                locking = getattr(msvcrt, "locking")
                lock_unlock = getattr(msvcrt, "LK_UNLCK")
                os.lseek(fd, 0, os.SEEK_SET)
                locking(fd, lock_unlock, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass

    def _read_path(self, path: Path) -> bytes | None:
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise CredentialStoreError(
                f"credential store cannot be read: {path}"
            ) from exc

    def _parse_container(self, raw: bytes) -> dict[str, Any]:
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CredentialStoreError(
                "credential store is corrupt"
            ) from exc
        if not isinstance(data, dict):
            raise CredentialStoreError("credential store is corrupt")
        schema_version = data.get("schema_version")
        if schema_version != CREDENTIAL_SCHEMA_VERSION:
            if isinstance(schema_version, int) and not isinstance(
                schema_version, bool
            ):
                raise CredentialStoreUnsupportedError(
                    "credential store schema version is unsupported"
                )
            raise CredentialStoreError("credential store is corrupt")
        if not isinstance(data.get("records"), dict):
            raise CredentialStoreError("credential store is corrupt")
        if not isinstance(data.get("key_id"), str):
            raise CredentialStoreError("credential store is corrupt")
        return data

    def _require_key(self, key_id: Any) -> CredentialKey:
        key = self.keyring.key_for(key_id)
        if key is None:
            raise CredentialKeyError(
                "credential store key id is not available: "
                f"{key_id if isinstance(key_id, str) else 'invalid'}"
            )
        return key

    def _read_container(
        self, *, for_mutation: bool = False
    ) -> tuple[dict[str, Any] | None, bytes | None]:
        self._check_store_permissions()
        primary = self._read_path(self.path)
        if primary is not None:
            try:
                container = self._parse_container(primary)
                self._require_key(container["key_id"])
                return container, primary
            except (
                CredentialKeyError,
                CredentialStoreUnsupportedError,
            ):
                # A valid primary this software cannot use (newer key or
                # schema) must never be replaced by a stale backup through
                # a mutation.  Reads may recover the previous generation;
                # writes require explicit recovery.
                if for_mutation:
                    raise
                # A rotation may have completed just before a crash left the
                # previous-generation backup behind.  A caller holding the
                # old key can still read that backup; a genuinely wrong key
                # fails both paths.
                backup = self._read_path(self.backup_path)
                if backup is None:
                    raise
                container = self._parse_container(backup)
                self._require_key(container["key_id"])
                return container, backup
            except CredentialStoreError:
                backup = self._read_path(self.backup_path)
                if backup is None:
                    raise
                container = self._parse_container(backup)
                self._require_key(container["key_id"])
                return container, backup
        backup = self._read_path(self.backup_path)
        if backup is None:
            return None, None
        container = self._parse_container(backup)
        self._require_key(container["key_id"])
        return container, backup

    def _seal(
        self, payload: Mapping[str, Any], key: CredentialKey, aad: bytes
    ) -> dict[str, str]:
        nonce = os.urandom(_NONCE_BYTES)
        plaintext = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        ciphertext = AESGCM(key.material).encrypt(nonce, plaintext, aad)
        return {
            "ciphertext": _b64encode(ciphertext),
            "nonce": _b64encode(nonce),
        }

    def _open(
        self,
        nonce_value: Any,
        ciphertext_value: Any,
        key: CredentialKey,
        aad: bytes,
        *,
        label: str,
    ) -> dict[str, Any]:
        nonce = _b64decode(nonce_value, f"{label} nonce")
        ciphertext = _b64decode(ciphertext_value, f"{label} ciphertext")
        if not 8 <= len(nonce) <= 128:
            raise CredentialDecryptionError(
                f"credential record {label} nonce length is invalid"
            )
        try:
            plaintext = AESGCM(key.material).decrypt(
                nonce, ciphertext, aad
            )
        except InvalidTag as exc:
            raise CredentialDecryptionError(
                f"credential record {label} authentication failed"
            ) from exc
        except ValueError as exc:
            raise CredentialDecryptionError(
                f"credential record {label} authentication failed"
            ) from exc
        try:
            payload = json.loads(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CredentialDecryptionError(
                f"credential record {label} payload is invalid"
            ) from exc
        if not isinstance(payload, dict):
            raise CredentialDecryptionError(
                f"credential record {label} payload is invalid"
            )
        return payload

    def _decrypt_blob(
        self, record_id: str, blob: Mapping[str, Any]
    ) -> StoredCredential:
        key = self._require_key(blob.get("key_id"))
        meta = self._open(
            blob.get("meta_nonce"),
            blob.get("meta_ciphertext"),
            key,
            _meta_aad(record_id),
            label="metadata",
        )
        stored = StoredCredential.from_payloads(meta, {})
        canonical = canonical_record_key(
            stored.issuer, stored.subject, stored.api_instance
        )
        secret = self._open(
            blob.get("nonce"),
            blob.get("ciphertext"),
            key,
            _secret_aad(canonical),
            label="secret",
        )
        return StoredCredential.from_payloads(meta, secret)

    def _encrypt_record(
        self, stored: StoredCredential, key: CredentialKey
    ) -> dict[str, str]:
        record_id = _record_id(
            stored.issuer, stored.subject, stored.api_instance
        )
        canonical = canonical_record_key(
            stored.issuer, stored.subject, stored.api_instance
        )
        meta = self._seal(stored.meta_payload(), key, _meta_aad(record_id))
        secret = self._seal(
            stored.secret_payload(), key, _secret_aad(canonical)
        )
        return {
            "ciphertext": secret["ciphertext"],
            "key_id": key.key_id,
            "meta_ciphertext": meta["ciphertext"],
            "meta_nonce": meta["nonce"],
            "nonce": secret["nonce"],
        }

    def _ensure_counters(
        self, container: Mapping[str, Any] | None
    ) -> tuple[int, int]:
        """Return non-reusable generation/version high-water counters.

        Counters live in the container and survive record deletion.  Legacy
        containers without counters are migrated by taking the maximum values
        from their existing records.
        """

        generation_counter = (
            container.get("generation_counter") if container else None
        )
        version_counter = (
            container.get("version_counter") if container else None
        )
        valid_generation = (
            isinstance(generation_counter, int)
            and not isinstance(generation_counter, bool)
            and generation_counter >= 0
        )
        valid_version = (
            isinstance(version_counter, int)
            and not isinstance(version_counter, bool)
            and version_counter >= 0
        )
        if valid_generation and valid_version:
            return (
                cast(int, generation_counter),
                cast(int, version_counter),
            )
        max_generation = (
            cast(int, generation_counter) if valid_generation else 0
        )
        max_version = cast(int, version_counter) if valid_version else 0
        if container is not None:
            for record_id, blob in container["records"].items():
                if not isinstance(record_id, str) or not isinstance(
                    blob, Mapping
                ):
                    raise CredentialStoreError(
                        "credential record entry is invalid"
                    )
                stored = self._decrypt_blob(record_id, blob)
                max_generation = max(max_generation, stored.generation)
                max_version = max(max_version, stored.version)
        return max_generation, max_version

    def _write_container(
        self,
        records: Mapping[str, Any],
        *,
        generation_counter: int,
        version_counter: int,
    ) -> None:
        container = {
            "generation_counter": generation_counter,
            "key_id": self.keyring.active.key_id,
            "records": dict(records),
            "schema_version": CREDENTIAL_SCHEMA_VERSION,
            "version_counter": version_counter,
        }
        payload = json.dumps(
            container,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        _atomic_write_bytes(self.path, payload)
        # A successful mutation supersedes any interrupted-rotation backup.
        try:
            self.backup_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning(
                "credential store backup cleanup failed: %s",
                type(exc).__name__,
            )

    async def _record_lock(self, record_id: str) -> asyncio.Lock:
        async with self._record_locks_guard:
            lock = self._record_locks.get(record_id)
            if lock is None:
                lock = asyncio.Lock()
                self._record_locks[record_id] = lock
            return lock

    def _load_stored_sync(
        self, issuer: str, subject: str, api_instance: str
    ) -> StoredCredential | None:
        container, _raw = self._read_container()
        if container is None:
            return None
        record_id = _record_id(issuer, subject, api_instance)
        blob = container["records"].get(record_id)
        if blob is None:
            return None
        if not isinstance(blob, Mapping):
            raise CredentialDecryptionError(
                "credential record entry is invalid"
            )
        stored = self._decrypt_blob(record_id, blob)
        if (
            stored.issuer != issuer.strip()
            or stored.subject != subject.strip()
            or normalize_api_instance(stored.api_instance)
            != normalize_api_instance(api_instance)
        ):
            raise CredentialDecryptionError(
                "credential record identity does not match its key"
            )
        return stored

    async def load_stored(
        self,
        *,
        issuer: str,
        subject: str,
        api_instance: str,
    ) -> StoredCredential | None:
        return await asyncio.to_thread(
            self._load_stored_sync, issuer, subject, api_instance
        )

    async def load(
        self,
        *,
        issuer: str,
        subject: str,
        api_instance: str,
    ) -> CredentialRecord | None:
        stored = await self.load_stored(
            issuer=issuer,
            subject=subject,
            api_instance=api_instance,
        )
        if stored is None or not stored.healthy:
            return None
        return stored.to_record()

    def _save_sync(
        self,
        record: CredentialRecord,
        credential_type: str | None,
    ) -> int:
        UserId(record.issuer, record.subject)
        api_instance = normalize_api_instance(record.api_instance)
        if not api_instance:
            raise ValueError("api_instance must be non-empty")
        selected_type = credential_type
        if selected_type is None:
            if record.username and record.password:
                selected_type = "username_password"
            elif record.access_token or record.refresh_token:
                selected_type = "token"
            else:
                raise ValueError("credential has no secret material")
        if selected_type not in CREDENTIAL_TYPES:
            raise ValueError("unsupported credential type")
        if selected_type == "username_password" and not (
            record.username and record.password
        ):
            raise ValueError(
                "username_password credentials require username and password"
            )
        if selected_type == "token" and not (
            record.access_token or record.refresh_token
        ):
            raise ValueError(
                "token credentials require an access or refresh token"
            )
        with self._file_lock():
            container, _raw = self._read_container(for_mutation=True)
            generation_counter, version_counter = self._ensure_counters(
                container
            )
            records = dict(container["records"]) if container else {}
            record_id = _record_id(
                record.issuer, record.subject, api_instance
            )
            existing: StoredCredential | None = None
            blob = records.get(record_id)
            if blob is not None:
                if not isinstance(blob, Mapping):
                    raise CredentialDecryptionError(
                        "credential record entry is invalid"
                    )
                existing = self._decrypt_blob(record_id, blob)
            if existing is not None:
                generation_counter = max(
                    generation_counter, existing.generation
                )
                version_counter = max(version_counter, existing.version)
            generation_counter += 1
            version_counter += 1
            now = _now_iso()
            stored = StoredCredential(
                issuer=record.issuer.strip(),
                subject=record.subject.strip(),
                api_instance=api_instance,
                credential_type=selected_type,
                username=record.username,
                password=record.password,
                access_token=record.access_token,
                refresh_token=record.refresh_token,
                tree_id=record.tree_id,
                version=version_counter,
                generation=generation_counter,
                key_id=self.keyring.active.key_id,
                created_at=existing.created_at if existing else now,
                updated_at=now,
                healthy=True,
            )
            records[record_id] = self._encrypt_record(
                stored, self.keyring.active
            )
            self._write_container(
                records,
                generation_counter=generation_counter,
                version_counter=version_counter,
            )
            return stored.version

    async def save(
        self,
        record: CredentialRecord,
        *,
        credential_type: str | None = None,
    ) -> int:
        async with self._mutation_lock:
            return await asyncio.to_thread(
                self._save_sync, record, credential_type
            )

    def _delete_sync(
        self, issuer: str, subject: str, api_instance: str
    ) -> bool:
        record_id = _record_id(issuer, subject, api_instance)
        with self._file_lock():
            container, _raw = self._read_container(for_mutation=True)
            if container is None or record_id not in container["records"]:
                return False
            generation_counter, version_counter = self._ensure_counters(
                container
            )
            records = dict(container["records"])
            blob = records[record_id]
            if not isinstance(blob, Mapping):
                raise CredentialDecryptionError(
                    "credential record entry is invalid"
                )
            deleted = self._decrypt_blob(record_id, blob)
            generation_counter = max(
                generation_counter, deleted.generation
            )
            version_counter = max(version_counter, deleted.version)
            del records[record_id]
            self._write_container(
                records,
                generation_counter=generation_counter,
                version_counter=version_counter,
            )
            return True

    async def delete(
        self,
        *,
        issuer: str,
        subject: str,
        api_instance: str,
    ) -> bool:
        async with self._mutation_lock:
            return await asyncio.to_thread(
                self._delete_sync, issuer, subject, api_instance
            )

    def _update_tokens_sync(
        self,
        issuer: str,
        subject: str,
        api_instance: str,
        update: TokenUpdate,
        expected_generation: int | None,
    ) -> int:
        record_id = _record_id(issuer, subject, api_instance)
        with self._file_lock():
            container, _raw = self._read_container(for_mutation=True)
            if container is None:
                raise CredentialStoreError(
                    "credential record does not exist"
                )
            blob = container["records"].get(record_id)
            if not isinstance(blob, Mapping):
                raise CredentialStoreError(
                    "credential record does not exist"
                )
            stored = self._decrypt_blob(record_id, blob)
            if (
                expected_generation is not None
                and stored.generation != expected_generation
            ):
                # The record was replaced by an operator after this client
                # was built.  Do not overwrite the replacement or mark it
                # unhealthy; report its version so the stale client is
                # evicted by the pool.
                return stored.version
            if not stored.healthy:
                raise CredentialStoreError(
                    "credential record is marked unhealthy"
                )
            if update.access_token is None and update.refresh_token is None:
                return stored.version
            generation_counter, version_counter = self._ensure_counters(
                container
            )
            generation_counter = max(
                generation_counter, stored.generation
            )
            version_counter = max(version_counter, stored.version) + 1
            if update.access_token is not None:
                stored.access_token = update.access_token
            if update.refresh_token is not None:
                stored.refresh_token = update.refresh_token
            stored.version = version_counter
            stored.updated_at = _now_iso()
            stored.key_id = self.keyring.active.key_id
            records = dict(container["records"])
            records[record_id] = self._encrypt_record(
                stored, self.keyring.active
            )
            self._write_container(
                records,
                generation_counter=generation_counter,
                version_counter=version_counter,
            )
            return stored.version

    async def update_tokens(
        self,
        *,
        issuer: str,
        subject: str,
        api_instance: str,
        update: TokenUpdate,
        expected_generation: int | None = None,
    ) -> int:
        """Persist refreshed tokens and increment the credential version.

        When ``expected_generation`` is supplied, the write is conditional:
        a record replaced by an operator has a newer generation, so a stale
        client's write-back is ignored and the current version is returned.
        """

        record_id = _record_id(issuer, subject, api_instance)
        lock = await self._record_lock(record_id)
        async with lock:
            async with self._mutation_lock:
                return await asyncio.to_thread(
                    self._update_tokens_sync,
                    issuer,
                    subject,
                    api_instance,
                    update,
                    expected_generation,
                )

    def _mark_unhealthy_sync(
        self,
        issuer: str,
        subject: str,
        api_instance: str,
        expected_generation: int | None,
    ) -> int:
        record_id = _record_id(issuer, subject, api_instance)
        with self._file_lock():
            container, _raw = self._read_container(for_mutation=True)
            if container is None:
                raise CredentialStoreError(
                    "credential record does not exist"
                )
            blob = container["records"].get(record_id)
            if not isinstance(blob, Mapping):
                raise CredentialStoreError(
                    "credential record does not exist"
                )
            stored = self._decrypt_blob(record_id, blob)
            if (
                expected_generation is not None
                and stored.generation != expected_generation
            ):
                return stored.version
            generation_counter, version_counter = self._ensure_counters(
                container
            )
            generation_counter = max(
                generation_counter, stored.generation
            )
            version_counter = max(version_counter, stored.version) + 1
            stored.healthy = False
            stored.version = version_counter
            stored.updated_at = _now_iso()
            stored.key_id = self.keyring.active.key_id
            records = dict(container["records"])
            records[record_id] = self._encrypt_record(
                stored, self.keyring.active
            )
            self._write_container(
                records,
                generation_counter=generation_counter,
                version_counter=version_counter,
            )
            return stored.version

    async def mark_unhealthy(
        self,
        *,
        issuer: str,
        subject: str,
        api_instance: str,
        expected_generation: int | None = None,
    ) -> int:
        """Mark a credential unhealthy so stale material is not reused.

        A generation precondition prevents a stale client's failure path
        from marking an operator-replaced credential unhealthy.
        """

        record_id = _record_id(issuer, subject, api_instance)
        lock = await self._record_lock(record_id)
        async with lock:
            async with self._mutation_lock:
                return await asyncio.to_thread(
                    self._mark_unhealthy_sync,
                    issuer,
                    subject,
                    api_instance,
                    expected_generation,
                )

    def _list_metadata_sync(self) -> list[dict[str, Any]]:
        container, _raw = self._read_container()
        if container is None:
            return []
        metadata: list[dict[str, Any]] = []
        for record_id, blob in container["records"].items():
            if not isinstance(record_id, str) or not isinstance(
                blob, Mapping
            ):
                raise CredentialDecryptionError(
                    "credential record entry is invalid"
                )
            stored = self._decrypt_blob(record_id, blob)
            metadata.append(stored.metadata())
        metadata.sort(
            key=lambda item: (
                item["issuer"],
                item["subject"],
                item["api_instance"],
            )
        )
        return metadata

    async def list_metadata(self) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._list_metadata_sync)

    def _check_sync(self) -> dict[str, Any]:
        status: dict[str, Any] = {
            "exists": self.path.exists(),
            "key_id": self.keyring.active.key_id,
            "ok": False,
            "path": str(self.path),
            "records": 0,
            "unhealthy": 0,
        }
        if os.name != "nt":
            try:
                directory_mode = stat.S_IMODE(
                    self.path.parent.stat().st_mode
                )
                status["directory_mode"] = f"{directory_mode:o}"
                if directory_mode & 0o077:
                    status["permission_warning"] = (
                        "credential store directory is accessible by "
                        "group/other; chmod 700 is required"
                    )
            except OSError:
                pass
        try:
            container, _raw = self._read_container()
            if container is None:
                status["ok"] = True
                return status
            if os.name != "nt":
                try:
                    file_mode = stat.S_IMODE(self.path.stat().st_mode)
                    status["file_mode"] = f"{file_mode:o}"
                    if file_mode & 0o077:
                        status["permission_warning"] = (
                            "credential store file is accessible by "
                            "group/other; chmod 600 is required"
                        )
                except OSError:
                    pass
            unhealthy = 0
            for record_id, blob in container["records"].items():
                if not isinstance(record_id, str) or not isinstance(
                    blob, Mapping
                ):
                    raise CredentialDecryptionError(
                        "credential record entry is invalid"
                    )
                stored = self._decrypt_blob(record_id, blob)
                if not stored.healthy:
                    unhealthy += 1
            status["records"] = len(container["records"])
            status["unhealthy"] = unhealthy
            status["ok"] = True
        except Exception as exc:
            status["error"] = type(exc).__name__
            if isinstance(exc, CredentialStoreError):
                status["detail"] = str(exc)
        return status

    async def check(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._check_sync)

    def _rotate_sync(self, new_key: CredentialKey) -> dict[str, Any]:
        old_keyring = self.keyring
        if new_key.key_id == old_keyring.active.key_id:
            raise CredentialKeyError("new credential key is already active")
        rotation_keyring = old_keyring.with_active(new_key)
        with self._file_lock():
            container, raw = self._read_container(for_mutation=True)
            generation_counter, version_counter = self._ensure_counters(
                container
            )
            records: dict[str, Any] = {}
            if container is not None:
                for record_id, blob in container["records"].items():
                    if not isinstance(record_id, str) or not isinstance(
                        blob, Mapping
                    ):
                        raise CredentialDecryptionError(
                            "credential record entry is invalid"
                        )
                    old_key = rotation_keyring.key_for(
                        blob.get("key_id")
                    )
                    if old_key is None:
                        raise CredentialKeyError(
                            "credential record key id is not available"
                        )
                    meta = self._open(
                        blob.get("meta_nonce"),
                        blob.get("meta_ciphertext"),
                        old_key,
                        _meta_aad(record_id),
                        label="metadata",
                    )
                    stored = StoredCredential.from_payloads(meta, {})
                    canonical = canonical_record_key(
                        stored.issuer,
                        stored.subject,
                        stored.api_instance,
                    )
                    secret = self._open(
                        blob.get("nonce"),
                        blob.get("ciphertext"),
                        old_key,
                        _secret_aad(canonical),
                        label="secret",
                    )
                    stored = StoredCredential.from_payloads(meta, secret)
                    generation_counter = max(
                        generation_counter, stored.generation
                    )
                    version_counter = max(
                        version_counter, stored.version
                    )
                    stored.key_id = new_key.key_id
                    records[record_id] = self._encrypt_record(
                        stored, new_key
                    )
            if raw is not None:
                _atomic_write_bytes(self.backup_path, raw)
            new_container = {
                "generation_counter": generation_counter,
                "key_id": new_key.key_id,
                "records": records,
                "schema_version": CREDENTIAL_SCHEMA_VERSION,
                "version_counter": version_counter,
            }
            payload = json.dumps(
                new_container,
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
            try:
                _atomic_write_bytes(self.path, payload)
            except BaseException:
                # The previous file is still intact; retain the backup for
                # recovery and leave the old key active.
                raise
            backup_removed = True
            try:
                self.backup_path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                backup_removed = False
                logger.warning(
                    "credential store rotation backup cleanup failed: %s",
                    type(exc).__name__,
                )
            self._keyring = CredentialKeyRing(new_key)
            result = {
                "backup_removed": backup_removed,
                "new_key_id": new_key.key_id,
                "old_key_id": old_keyring.active.key_id,
                "records": len(records),
                "rotated_at": _now_iso(),
            }
            logger.info(
                "credential store rotated: old_key_id=%s new_key_id=%s "
                "records=%d",
                result["old_key_id"],
                result["new_key_id"],
                result["records"],
            )
            return result

    async def rotate(self, new_key: CredentialKey) -> dict[str, Any]:
        """Re-encrypt every record under ``new_key`` atomically."""

        async with self._mutation_lock:
            return await asyncio.to_thread(self._rotate_sync, new_key)


class CredentialStoreProvider:
    """Adapt an encrypted store to WS1's ``CredentialProvider`` protocol."""

    def __init__(
        self,
        store: EncryptedFileCredentialStore,
        *,
        allow_token_credentials: bool = True,
    ) -> None:
        self._store = store
        self._allow_token_credentials = allow_token_credentials

    async def load(
        self,
        *,
        issuer: str,
        subject: str,
        api_instance: str,
    ) -> CredentialRecord | None:
        stored = await self._store.load_stored(
            issuer=issuer,
            subject=subject,
            api_instance=api_instance,
        )
        if stored is None or not stored.healthy:
            return None
        if (
            not self._allow_token_credentials
            and stored.credential_type == "token"
        ):
            raise CredentialWriteBackDisabledError(
                "token credential write-back is disabled; "
                "register a username/password credential"
            )
        return stored.to_record()


class CredentialTokenSink:
    """Persist one client's refreshed tokens through the WS1 pool."""

    def __init__(
        self,
        store: EncryptedFileCredentialStore,
        pool: Any,
        *,
        issuer: str,
        subject: str,
        api_instance: str,
        credential_version: int,
        generation: int | None = None,
    ) -> None:
        self._store = store
        self._pool = pool
        self._issuer = issuer
        self._subject = subject
        self._api_instance = api_instance
        self._credential_version = credential_version
        self._generation = generation

    async def _persist(self, update: TokenUpdate) -> int:
        try:
            return await self._store.update_tokens(
                issuer=self._issuer,
                subject=self._subject,
                api_instance=self._api_instance,
                update=update,
                expected_generation=self._generation,
            )
        except Exception:
            try:
                await self._store.mark_unhealthy(
                    issuer=self._issuer,
                    subject=self._subject,
                    api_instance=self._api_instance,
                    expected_generation=self._generation,
                )
            except Exception:
                pass
            raise

    async def __call__(self, update: TokenUpdate) -> int | None:
        new_version = await self._pool.write_back_tokens(
            user_id=UserId(self._issuer, self._subject),
            credential_version=self._credential_version,
            update=update,
            sink=self._persist,
        )
        self._credential_version = new_version
        return new_version


class CredentialTokenSinkFactory:
    """Bind a token sink to the credential used to build a client."""

    def __init__(
        self,
        store: EncryptedFileCredentialStore,
        pool: Any,
        *,
        write_back_enabled: bool = True,
    ) -> None:
        self._store = store
        self._pool = pool
        self._write_back_enabled = write_back_enabled

    def __call__(self, record: CredentialRecord) -> CredentialTokenSink | None:
        if not self._write_back_enabled:
            return None
        return CredentialTokenSink(
            self._store,
            self._pool,
            issuer=record.issuer,
            subject=record.subject,
            api_instance=record.api_instance,
            credential_version=record.version,
            generation=record.generation,
        )
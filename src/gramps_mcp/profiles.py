from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, SecretStr, field_validator

DEFAULT_PROFILES_PATH = Path("~/.config/gramps-mcp/profiles.json")
PROFILE_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def validate_api_url(value: str, *, label: str = "api_url") -> str:
    """Validate a Gramps API base URL without embedded secrets or suffixes.

    Userinfo, query strings, and fragments are rejected because they can leak
    credentials into diagnostics and break path construction.
    """

    cleaned = (value or "").strip().rstrip("/")
    parsed = urlsplit(cleaned)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or "?" in cleaned
        or "#" in cleaned
        or any(char.isspace() for char in cleaned)
    ):
        raise ValueError(
            f"{label} must be an absolute http(s) URL without userinfo, "
            "query, or fragment"
        )
    return cleaned


@dataclass(frozen=True, slots=True)
class ConnectionProfile:
    """A named, tree-scoped Gramps Web connection."""

    name: str
    api_url: str
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    access_token: str | None = field(default=None, repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    timeout: float = 30.0

    @property
    def has_credentials(self) -> bool:
        return bool(
            self.access_token
            or self.refresh_token
            or (self.username and self.password)
        )


@dataclass(frozen=True, slots=True)
class ProfileRegistry:
    """The profiles loaded from one JSON file."""

    profiles: dict[str, ConnectionProfile] = field(default_factory=dict)
    default: str | None = None
    source: Path | None = None
    permission_warning: str | None = None

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self.profiles))

    def get(self, name: str) -> ConnectionProfile | None:
        return self.profiles.get(name)


class _ProfileModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_url: str
    username: str | None = None
    password: SecretStr | None = None
    access_token: SecretStr | None = None
    refresh_token: SecretStr | None = None
    timeout: float = 30.0

    @field_validator("api_url")
    @classmethod
    def _valid_api_url(cls, value: str) -> str:
        return validate_api_url(value)

    @field_validator("timeout")
    @classmethod
    def _valid_timeout(cls, value: float) -> float:
        if not 0 < value <= 300:
            raise ValueError("must be greater than 0 and at most 300")
        return value


class _ProfileFileModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default: str | None = None
    profiles: dict[str, _ProfileModel] = {}

    @field_validator("profiles")
    @classmethod
    def _valid_names(cls, value: dict[str, _ProfileModel]) -> dict[str, _ProfileModel]:
        for name in value:
            if not PROFILE_NAME_PATTERN.match(name):
                raise ValueError(
                    f"profile name {name!r} must match "
                    "^[a-z0-9][a-z0-9_-]{0,31}$"
                )
        return value


def _secret(value: SecretStr | None) -> str | None:
    return value.get_secret_value() if value is not None else None


def _validation_message(path: Path, exc: Exception) -> str:
    """Describe validation failures without echoing submitted secret values."""

    from pydantic import ValidationError

    if isinstance(exc, ValidationError):
        details = []
        for error in exc.errors():
            location = ".".join(str(part) for part in error.get("loc", ()))
            message = error.get("msg", "invalid value")
            details.append(f"{location}: {message}" if location else message)
        return f"Invalid profile file {path}: " + "; ".join(details)
    return f"Invalid profile file {path}: {exc}"


def load_profile_registry(path: str | Path | None = None) -> ProfileRegistry:
    """Load named connection profiles.

    A missing file is not an error; it simply yields an empty registry. Invalid
    JSON and validation failures identify the file and field without including
    the submitted values, which may be credentials.
    """

    if path is None:
        configured = os.environ.get("GRAMPS_MCP_PROFILES_FILE")
        path = Path(configured).expanduser() if configured else DEFAULT_PROFILES_PATH
    source = Path(path).expanduser()
    if source.exists() and not source.is_file():
        raise ValueError(f"Profile path {source} is not a file")
    if not source.is_file():
        return ProfileRegistry(source=source)

    permission_warning = None
    if os.name == "posix":
        mode = stat.S_IMODE(source.stat().st_mode)
        if mode & 0o077:
            permission_warning = (
                f"Profile file {source} is group/world accessible "
                f"(mode {mode:04o}); run chmod 600 {source}."
            )

    try:
        raw = source.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"Could not read profile file {source}: {exc}") from exc
    try:
        payload: Any = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Invalid profile file {source}: invalid JSON at line "
            f"{exc.lineno} column {exc.colno}: {exc.msg}"
        ) from exc
    if not isinstance(payload, dict):
        raise ValueError(f"Invalid profile file {source}: expected a JSON object")

    try:
        parsed = _ProfileFileModel.model_validate(payload)
    except Exception as exc:
        raise ValueError(_validation_message(source, exc)) from exc

    if parsed.default is not None and parsed.default not in parsed.profiles:
        raise ValueError(
            f"Invalid profile file {source}: default profile "
            f"{parsed.default!r} is not defined"
        )

    profiles = {
        name: ConnectionProfile(
            name=name,
            api_url=model.api_url,
            username=model.username,
            password=_secret(model.password),
            access_token=_secret(model.access_token),
            refresh_token=_secret(model.refresh_token),
            timeout=model.timeout,
        )
        for name, model in parsed.profiles.items()
    }
    return ProfileRegistry(
        profiles=profiles,
        default=parsed.default,
        source=source,
        permission_warning=permission_warning,
    )
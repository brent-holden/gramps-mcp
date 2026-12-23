from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_CONFIG_PATH = Path("~/.config/gramps-mcp/gramps.env")


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _load_env_file() -> Path:
    config_path = Path(
        os.environ.get("GRAMPS_MCP_CONFIG", str(DEFAULT_CONFIG_PATH))
    ).expanduser()
    if config_path.is_file():
        load_dotenv(config_path, override=False)
    return config_path


def writes_enabled() -> bool:
    """Return the write gate without requiring Gramps credentials."""

    _load_env_file()
    return _env_bool("GRAMPS_MCP_ENABLE_WRITES", False)


def admin_enabled() -> bool:
    """Return whether administrative write tools are enabled."""

    _load_env_file()
    return _env_bool("GRAMPS_MCP_ENABLE_ADMIN", False)


def enabled_toolsets() -> frozenset[str]:
    """Return the requested tool categories, defaulting to all."""

    _load_env_file()
    raw = os.environ.get("GRAMPS_MCP_TOOLSETS", "all")
    return frozenset(
        item.strip().lower() for item in raw.split(",") if item.strip()
    ) or frozenset({"all"})


def http_auth_config() -> tuple[str | None, str, str]:
    """Return (bearer token, issuer URL, resource URL) for HTTP transport."""

    _load_env_file()
    token = os.environ.get("GRAMPS_MCP_HTTP_TOKEN") or None
    issuer = os.environ.get(
        "GRAMPS_MCP_HTTP_ISSUER_URL", "http://127.0.0.1:8000"
    )
    resource = os.environ.get("GRAMPS_MCP_HTTP_RESOURCE_URL", issuer)
    return token, issuer, resource


@dataclass(frozen=True, slots=True)
class Settings:
    """Runtime configuration.

    Secrets are deliberately excluded from repr so they do not appear in logs.
    """

    api_url: str
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    access_token: str | None = field(default=None, repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    enable_writes: bool = False
    timeout: float = 30.0
    media_root: Path | None = None
    import_root: Path | None = None
    max_upload_bytes: int = 25 * 1024 * 1024
    max_download_bytes: int = 25 * 1024 * 1024
    toolsets: frozenset[str] = frozenset({"all"})
    enable_admin: bool = False
    audit_log: Path | None = None
    download_dir: Path | None = None
    http_token: str | None = field(default=None, repr=False)
    http_issuer_url: str = "http://127.0.0.1:8000"
    http_resource_url: str = "http://127.0.0.1:8000"
    review_dir: Path = Path("~/.local/state/gramps-mcp/reviews")
    review_actor: str = "local"

    @property
    def has_credentials(self) -> bool:
        return bool(
            self.access_token
            or self.refresh_token
            or (self.username and self.password)
        )


def load_settings() -> Settings:
    """Load settings from the environment and an optional mode-0600 env file.

    Environment variables win over the file. The default file location is
    ~/.config/gramps-mcp/gramps.env; set GRAMPS_MCP_CONFIG to override it.
    """

    config_path = _load_env_file()

    api_url = os.environ.get(
        "GRAMPS_API_URL", "http://localhost:5001"
    ).rstrip("/")
    if not api_url.startswith(("http://", "https://")):
        raise ValueError("GRAMPS_API_URL must start with http:// or https://")

    def optional_dir(name: str) -> Path | None:
        value = os.environ.get(name)
        return Path(value).expanduser().resolve() if value else None

    media_root = optional_dir("GRAMPS_MCP_MEDIA_ROOT")
    import_root = optional_dir("GRAMPS_MCP_IMPORT_ROOT")
    download_dir = optional_dir("GRAMPS_MCP_DOWNLOAD_DIR")
    audit_log_value = os.environ.get("GRAMPS_MCP_AUDIT_LOG")
    audit_log = (
        Path(audit_log_value).expanduser()
        if audit_log_value
        else None
    )
    http_token, http_issuer, http_resource = http_auth_config()
    review_dir_value = os.environ.get("GRAMPS_MCP_REVIEW_DIR")
    if review_dir_value:
        review_dir = Path(review_dir_value).expanduser()
    else:
        state_home = Path(
            os.environ.get("XDG_STATE_HOME", "~/.local/state")
        ).expanduser()
        review_dir = state_home / "gramps-mcp" / "reviews"
    review_actor = (
        os.environ.get("GRAMPS_MCP_REVIEW_ACTOR", "local").strip()[:100]
        or "local"
    )

    settings = Settings(
        api_url=api_url,
        username=os.environ.get("GRAMPS_USERNAME"),
        password=os.environ.get("GRAMPS_PASSWORD"),
        access_token=os.environ.get("GRAMPS_ACCESS_TOKEN")
        or os.environ.get("GRAMPS_API_TOKEN"),
        refresh_token=os.environ.get("GRAMPS_REFRESH_TOKEN"),
        enable_writes=_env_bool("GRAMPS_MCP_ENABLE_WRITES", False),
        timeout=float(os.environ.get("GRAMPS_MCP_TIMEOUT", "30")),
        media_root=media_root,
        import_root=import_root,
        max_upload_bytes=int(
            os.environ.get("GRAMPS_MCP_MAX_UPLOAD_BYTES", str(25 * 1024 * 1024))
        ),
        max_download_bytes=int(
            os.environ.get(
                "GRAMPS_MCP_MAX_DOWNLOAD_BYTES", str(25 * 1024 * 1024)
            )
        ),
        toolsets=enabled_toolsets(),
        enable_admin=_env_bool("GRAMPS_MCP_ENABLE_ADMIN", False),
        audit_log=audit_log,
        download_dir=download_dir,
        http_token=http_token,
        http_issuer_url=http_issuer,
        http_resource_url=http_resource,
        review_dir=review_dir,
        review_actor=review_actor,
    )
    if not settings.has_credentials:
        raise ValueError(
            "No Gramps credentials configured. Set GRAMPS_USERNAME and "
            "GRAMPS_PASSWORD, or GRAMPS_ACCESS_TOKEN, in the environment or "
            f"{config_path}."
        )
    return settings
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
    """Return the write gate without requiring Gramps credentials.

    Tool registration happens before a client connects, so this must not
    raise when credentials are absent.
    """

    _load_env_file()
    return _env_bool("GRAMPS_MCP_ENABLE_WRITES", False)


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

    media_root_value = os.environ.get("GRAMPS_MCP_MEDIA_ROOT")
    media_root = (
        Path(media_root_value).expanduser().resolve()
        if media_root_value
        else None
    )
    import_root_value = os.environ.get("GRAMPS_MCP_IMPORT_ROOT")
    import_root = (
        Path(import_root_value).expanduser().resolve()
        if import_root_value
        else None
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
    )
    if not settings.has_credentials:
        raise ValueError(
            "No Gramps credentials configured. Set GRAMPS_USERNAME and "
            "GRAMPS_PASSWORD, or GRAMPS_ACCESS_TOKEN, in the environment or "
            f"{config_path}."
        )
    return settings
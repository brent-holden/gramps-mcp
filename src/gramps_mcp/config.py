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

    config_path = Path(
        os.environ.get("GRAMPS_MCP_CONFIG", str(DEFAULT_CONFIG_PATH))
    ).expanduser()
    if config_path.is_file():
        load_dotenv(config_path, override=False)

    api_url = os.environ.get(
        "GRAMPS_API_URL", "http://localhost:5001"
    ).rstrip("/")
    if not api_url.startswith(("http://", "https://")):
        raise ValueError("GRAMPS_API_URL must start with http:// or https://")

    settings = Settings(
        api_url=api_url,
        username=os.environ.get("GRAMPS_USERNAME"),
        password=os.environ.get("GRAMPS_PASSWORD"),
        access_token=os.environ.get("GRAMPS_ACCESS_TOKEN")
        or os.environ.get("GRAMPS_API_TOKEN"),
        refresh_token=os.environ.get("GRAMPS_REFRESH_TOKEN"),
        enable_writes=_env_bool("GRAMPS_MCP_ENABLE_WRITES", False),
        timeout=float(os.environ.get("GRAMPS_MCP_TIMEOUT", "30")),
    )
    if not settings.has_credentials:
        raise ValueError(
            "No Gramps credentials configured. Set GRAMPS_USERNAME and "
            "GRAMPS_PASSWORD, or GRAMPS_ACCESS_TOKEN, in the environment or "
            f"{config_path}."
        )
    return settings
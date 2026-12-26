from __future__ import annotations

import hashlib
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from dotenv import load_dotenv

DEFAULT_CONFIG_PATH = Path("~/.config/gramps-mcp/gramps.env")


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    return max(minimum, min(value, maximum))


def _env_float(name: str, default: float, minimum: float, maximum: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number") from exc
    return max(minimum, min(value, maximum))


def _env_csv(name: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    raw = os.environ.get(name)
    if raw is None:
        return tuple(default)
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _validate_scope(scope: str, name: str) -> None:
    if not scope or any(
        ord(char) <= 0x20 or ord(char) >= 0x7F or char in {'"', "\\"}
        for char in scope
    ):
        raise ValueError(f"{name} contains an invalid scope: {scope!r}")


def validate_http_auth_url(url: str, name: str) -> None:
    """Validate an OAuth/OIDC endpoint URL without embedded credentials."""

    parsed = urlsplit(url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username
        or parsed.password
    ):
        raise ValueError(
            f"{name} must be an http(s) URL without embedded credentials"
        )
    if parsed.scheme != "https" and (parsed.hostname or "") not in {
        "localhost",
        "127.0.0.1",
        "::1",
    }:
        raise ValueError(
            f"{name} must use HTTPS unless it points to localhost"
        )


def _validate_introspection_url(url: str) -> None:
    validate_http_auth_url(url, "GRAMPS_MCP_HTTP_INTROSPECTION_URL")


# Only asymmetric JWS algorithms are accepted for JWT access tokens.  HMAC
# algorithms would make algorithm-confusion attacks possible when the JWKS
# contains public keys, and "none" provides no authentication at all.
JWT_ASYMMETRIC_ALGORITHMS = frozenset(
    {
        "RS256",
        "RS384",
        "RS512",
        "PS256",
        "PS384",
        "PS512",
        "ES256",
        "ES384",
        "ES512",
        "EdDSA",
    }
)
DEFAULT_JWT_ALGORITHMS = (
    "RS256",
    "RS384",
    "RS512",
    "PS256",
    "PS384",
    "PS512",
    "ES256",
    "ES384",
    "ES512",
    "EdDSA",
)


def _default_data_dir() -> Path:
    if os.name == "nt":
        base = Path(
            os.environ.get("LOCALAPPDATA", "~/AppData/Local")
        ).expanduser()
    else:
        base = Path(
            os.environ.get("XDG_DATA_HOME", "~/.local/share")
        ).expanduser()
    return base / "gramps-mcp"


def _default_state_dir() -> Path:
    if os.name == "nt":
        base = Path(
            os.environ.get("LOCALAPPDATA", "~/AppData/Local")
        ).expanduser()
    else:
        base = Path(
            os.environ.get("XDG_STATE_HOME", "~/.local/state")
        ).expanduser()
    return base / "gramps-mcp"


def _default_journal_dir() -> Path:
    configured = os.environ.get("GRAMPS_MCP_JOURNAL_DIR")
    if configured:
        return Path(configured).expanduser()
    return _default_state_dir() / "journal"


def default_credential_store_path() -> Path:
    """Return the global credential-store path, before tenant paths exist.

    ``GRAMPS_MCP_CREDENTIAL_STORE`` is an exact file path.  Otherwise the
    store lives under ``GRAMPS_MCP_DATA_DIR/credentials`` when set, or the
    platform data directory (``~/.local/share/gramps-mcp`` on POSIX).
    """

    configured = os.environ.get("GRAMPS_MCP_CREDENTIAL_STORE")
    if configured:
        return Path(configured).expanduser()
    data_dir = os.environ.get("GRAMPS_MCP_DATA_DIR")
    base = Path(data_dir).expanduser() if data_dir else _default_data_dir()
    return base / "credentials" / "credentials.json"


def _load_env_file() -> Path:
    config_path = Path(
        os.environ.get("GRAMPS_MCP_CONFIG", str(DEFAULT_CONFIG_PATH))
    ).expanduser()
    if config_path.is_file():
        load_dotenv(config_path, override=False)
    return config_path


def account_identity(
    username: str | None,
    access_token: str | None,
    refresh_token: str | None,
) -> str:
    """Return a stable, non-secret account key for local index isolation.

    Usernames are already non-secret. Token-only authentication uses a hash
    of the long-lived refresh token when available, otherwise the access
    token; the raw token is never written to paths or metadata.
    """

    user = (username or "").strip()
    if user:
        return user
    refresh = (refresh_token or "").strip()
    access = (access_token or "").strip()
    token = refresh or access
    if not token:
        return ""
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
    return f"token:{digest}"


def writes_enabled() -> bool:
    """Return the write gate without requiring Gramps credentials."""

    _load_env_file()
    return _env_bool("GRAMPS_MCP_ENABLE_WRITES", False)


def admin_enabled() -> bool:
    """Return whether administrative write tools are enabled."""

    _load_env_file()
    return _env_bool("GRAMPS_MCP_ENABLE_ADMIN", False)


def configured_toolsets() -> frozenset[str] | None:
    """Return explicit ``GRAMPS_MCP_TOOLSETS``, or ``None`` when unset.

    An empty value is treated as unset because MCPB may pass a blank string
    when the user has not chosen categories. This lets client-profile
    selection apply instead of accidentally meaning ``all``.
    """

    _load_env_file()
    raw = os.environ.get("GRAMPS_MCP_TOOLSETS")
    if raw is None:
        return None
    selected = frozenset(
        item.strip().lower() for item in raw.split(",") if item.strip()
    )
    return selected or None


def enabled_toolsets() -> frozenset[str]:
    """Return the requested tool categories, defaulting to essential."""

    return configured_toolsets() or frozenset({"essential"})


@dataclass(frozen=True, slots=True)
class HttpAuthConfig:
    """HTTP transport authentication configuration.

    Secrets are excluded from repr so diagnostics never print them.
    """

    token: str | None = field(default=None, repr=False)
    issuer_url: str = "http://127.0.0.1:8000"
    resource_url: str = "http://127.0.0.1:8000"
    required_scopes: tuple[str, ...] = ("gramps",)
    validate_token_resource: bool = False
    introspection_url: str | None = None
    introspection_client_id: str | None = None
    introspection_client_secret: str | None = field(default=None, repr=False)
    introspection_auth_method: str = "client_secret_basic"
    introspection_cache_ttl: float = 60.0
    introspection_timeout: float = 10.0
    require_subject: bool = False
    jwt_enabled: bool = False
    oidc_discovery_url: str | None = None
    jwks_url: str | None = None
    jwt_algorithms: tuple[str, ...] = DEFAULT_JWT_ALGORITHMS
    jwt_audience: str | None = None
    jwt_clock_skew: float = 60.0
    jwks_cache_ttl: float = 300.0
    jwks_min_refresh_interval: float = 30.0
    jwks_negative_ttl: float = 30.0
    # JWT access tokens must carry a subject; this is fixed on for the
    # verifier and exists so per-user startup validation can assert it.
    jwt_require_subject: bool = True

    @property
    def enabled(self) -> bool:
        return bool(self.token or self.introspection_url or self.jwt_enabled)

    @property
    def mode(self) -> str:
        methods: list[str] = []
        if self.token:
            methods.append("static")
        if self.introspection_url:
            methods.append("introspection")
        if self.jwt_enabled:
            methods.append("jwt")
        return "+".join(methods) if methods else "none"

    @property
    def jwt_discovery_url(self) -> str | None:
        """Return the configured or issuer-derived OIDC discovery URL."""

        if self.oidc_discovery_url:
            return self.oidc_discovery_url
        if not self.jwt_enabled:
            return None
        return (
            self.issuer_url.rstrip("/")
            + "/.well-known/openid-configuration"
        )

    @property
    def jwt_audience_value(self) -> str | None:
        """Return the configured audience, defaulting to the resource URL."""

        return self.jwt_audience or self.resource_url


def http_auth_config() -> HttpAuthConfig:
    """Return the HTTP transport authentication configuration."""

    _load_env_file()
    token = os.environ.get("GRAMPS_MCP_HTTP_TOKEN") or None
    issuer = os.environ.get(
        "GRAMPS_MCP_HTTP_ISSUER_URL", "http://127.0.0.1:8000"
    )
    resource = os.environ.get("GRAMPS_MCP_HTTP_RESOURCE_URL", issuer)
    introspection_url = (
        os.environ.get("GRAMPS_MCP_HTTP_INTROSPECTION_URL") or ""
    ).strip() or None
    auth_method = (
        os.environ.get(
            "GRAMPS_MCP_HTTP_INTROSPECTION_AUTH_METHOD", "client_secret_basic"
        ).strip()
        or "client_secret_basic"
    )
    if auth_method not in {"client_secret_basic", "client_secret_post", "none"}:
        raise ValueError(
            "GRAMPS_MCP_HTTP_INTROSPECTION_AUTH_METHOD must be "
            "client_secret_basic, client_secret_post, or none"
        )
    client_id = os.environ.get("GRAMPS_MCP_HTTP_INTROSPECTION_CLIENT_ID") or None
    client_secret = (
        os.environ.get("GRAMPS_MCP_HTTP_INTROSPECTION_CLIENT_SECRET") or None
    )

    if introspection_url:
        _validate_introspection_url(introspection_url)
        if not os.environ.get("GRAMPS_MCP_HTTP_ISSUER_URL"):
            raise ValueError(
                "GRAMPS_MCP_HTTP_INTROSPECTION_URL requires an explicit "
                "GRAMPS_MCP_HTTP_ISSUER_URL"
            )
        if not os.environ.get("GRAMPS_MCP_HTTP_RESOURCE_URL"):
            raise ValueError(
                "GRAMPS_MCP_HTTP_INTROSPECTION_URL requires an explicit "
                "GRAMPS_MCP_HTTP_RESOURCE_URL"
            )
        if auth_method in {"client_secret_basic", "client_secret_post"} and not (
            client_id and client_secret
        ):
            raise ValueError(
                "Introspection client authentication requires "
                "GRAMPS_MCP_HTTP_INTROSPECTION_CLIENT_ID and "
                "GRAMPS_MCP_HTTP_INTROSPECTION_CLIENT_SECRET"
            )

    if "GRAMPS_MCP_HTTP_REQUIRED_SCOPES" in os.environ:
        required_scopes = _env_csv("GRAMPS_MCP_HTTP_REQUIRED_SCOPES")
    else:
        required_scopes = () if introspection_url else ("gramps",)
    for scope in required_scopes:
        _validate_scope(scope, "GRAMPS_MCP_HTTP_REQUIRED_SCOPES")

    if "GRAMPS_MCP_HTTP_VALIDATE_TOKEN_RESOURCE" in os.environ:
        validate_token_resource = _env_bool(
            "GRAMPS_MCP_HTTP_VALIDATE_TOKEN_RESOURCE", False
        )
    else:
        # Introspection-only deployments must not accept any active token the
        # IdP happens to issue. Audience validation is the safe default; an
        # explicit scope policy is the alternative.
        validate_token_resource = bool(introspection_url)
    if (
        introspection_url
        and not required_scopes
        and not validate_token_resource
    ):
        raise ValueError(
            "Introspection requires an access restriction: set "
            "GRAMPS_MCP_HTTP_REQUIRED_SCOPES or enable "
            "GRAMPS_MCP_HTTP_VALIDATE_TOKEN_RESOURCE"
        )

    jwt_enabled = _env_bool("GRAMPS_MCP_HTTP_JWT_ENABLED", False)
    oidc_discovery_url = (
        os.environ.get("GRAMPS_MCP_HTTP_OIDC_DISCOVERY_URL") or ""
    ).strip() or None
    explicit_discovery_url = oidc_discovery_url is not None
    jwks_url = (
        os.environ.get("GRAMPS_MCP_HTTP_JWKS_URL") or ""
    ).strip() or None
    if "GRAMPS_MCP_HTTP_JWT_ALGORITHMS" in os.environ:
        jwt_algorithms = _env_csv("GRAMPS_MCP_HTTP_JWT_ALGORITHMS")
        if not jwt_algorithms:
            raise ValueError(
                "GRAMPS_MCP_HTTP_JWT_ALGORITHMS must name at least one "
                "asymmetric algorithm"
            )
    else:
        jwt_algorithms = DEFAULT_JWT_ALGORITHMS
    invalid_algorithms = [
        algorithm
        for algorithm in jwt_algorithms
        if algorithm not in JWT_ASYMMETRIC_ALGORITHMS
    ]
    if invalid_algorithms:
        raise ValueError(
            "GRAMPS_MCP_HTTP_JWT_ALGORITHMS only supports asymmetric "
            f"algorithms; rejected: {', '.join(invalid_algorithms)}"
        )
    jwt_audience = (
        os.environ.get("GRAMPS_MCP_HTTP_JWT_AUDIENCE") or ""
    ).strip() or None
    if jwt_audience is not None and any(
        ord(char) <= 0x20 or ord(char) >= 0x7F for char in jwt_audience
    ):
        raise ValueError(
            "GRAMPS_MCP_HTTP_JWT_AUDIENCE contains invalid characters"
        )
    if jwt_enabled:
        if oidc_discovery_url is None:
            oidc_discovery_url = (
                issuer.rstrip("/")
                + "/.well-known/openid-configuration"
            )
        if jwt_audience is None:
            jwt_audience = resource
        if jwks_url:
            validate_http_auth_url(jwks_url, "GRAMPS_MCP_HTTP_JWKS_URL")
            if explicit_discovery_url:
                validate_http_auth_url(
                    oidc_discovery_url,
                    "GRAMPS_MCP_HTTP_OIDC_DISCOVERY_URL",
                )
        else:
            # The discovery URL is used when no explicit JWKS endpoint is
            # configured, so validate the effective (possibly derived) URL.
            validate_http_auth_url(
                oidc_discovery_url,
                "GRAMPS_MCP_HTTP_OIDC_DISCOVERY_URL",
            )

    introspection_timeout = _env_float(
        "GRAMPS_MCP_HTTP_INTROSPECTION_TIMEOUT", 10.0, 0.0, 300.0
    )
    if introspection_timeout <= 0:
        raise ValueError("GRAMPS_MCP_HTTP_INTROSPECTION_TIMEOUT must be positive")

    return HttpAuthConfig(
        token=token,
        issuer_url=issuer,
        resource_url=resource,
        required_scopes=required_scopes,
        validate_token_resource=validate_token_resource,
        introspection_url=introspection_url,
        introspection_client_id=client_id,
        introspection_client_secret=client_secret,
        introspection_auth_method=auth_method,
        introspection_cache_ttl=_env_float(
            "GRAMPS_MCP_HTTP_INTROSPECTION_CACHE_TTL", 60.0, 0.0, 86400.0
        ),
        introspection_timeout=introspection_timeout,
        require_subject=_env_bool("GRAMPS_MCP_HTTP_REQUIRE_SUBJECT", False),
        jwt_enabled=jwt_enabled,
        oidc_discovery_url=oidc_discovery_url,
        jwks_url=jwks_url,
        jwt_algorithms=jwt_algorithms,
        jwt_audience=jwt_audience,
        jwt_clock_skew=_env_float(
            "GRAMPS_MCP_HTTP_CLOCK_SKEW", 60.0, 0.0, 3600.0
        ),
        jwks_cache_ttl=_env_float(
            "GRAMPS_MCP_HTTP_JWKS_CACHE_TTL", 300.0, 0.0, 86400.0
        ),
        jwks_min_refresh_interval=_env_float(
            "GRAMPS_MCP_HTTP_JWKS_MIN_REFRESH_INTERVAL", 30.0, 0.0, 3600.0
        ),
        jwks_negative_ttl=_env_float(
            "GRAMPS_MCP_HTTP_JWKS_NEGATIVE_TTL", 30.0, 0.0, 3600.0
        ),
    )


IDENTITY_MODES = frozenset({"local", "per-user", "service"})


@dataclass(frozen=True, slots=True)
class AbuseConfig:
    """Inbound abuse-control configuration.

    ``enabled=None`` means automatic: disabled for local mode, enabled for
    multi-user modes.  Multi-user startup validates that every limit is
    non-zero unless ``allow_unlimited`` is explicitly set.
    """

    enabled: bool | None = None
    allow_unlimited: bool = False
    user_rate_per_minute: int = 60
    user_burst: int = 20
    user_concurrency: int = 4
    ip_rate_per_minute: int = 120
    ip_concurrency: int = 32
    user_budget_per_hour: int = 2000
    max_keys: int = 4096
    key_ttl: float = 3600.0
    trusted_proxies: tuple[str, ...] = ()


def abuse_config() -> AbuseConfig:
    """Return the inbound abuse-control configuration.

    Zero values are preserved here so multi-user startup validation can
    reject them; local mode treats zero as an explicitly unlimited dimension.
    """

    _load_env_file()
    enabled_raw = os.environ.get("GRAMPS_MCP_ABUSE_ENABLED")
    enabled = None if enabled_raw is None else _env_bool(
        "GRAMPS_MCP_ABUSE_ENABLED", False
    )
    return AbuseConfig(
        enabled=enabled,
        allow_unlimited=_env_bool(
            "GRAMPS_MCP_ABUSE_ALLOW_UNLIMITED", False
        ),
        user_rate_per_minute=_env_int(
            "GRAMPS_MCP_ABUSE_USER_RATE_PER_MINUTE", 60, 0, 1_000_000
        ),
        user_burst=_env_int(
            "GRAMPS_MCP_ABUSE_USER_BURST", 20, 0, 1_000_000
        ),
        user_concurrency=_env_int(
            "GRAMPS_MCP_ABUSE_USER_CONCURRENCY", 4, 0, 10_000
        ),
        ip_rate_per_minute=_env_int(
            "GRAMPS_MCP_ABUSE_IP_RATE_PER_MINUTE", 120, 0, 1_000_000
        ),
        ip_concurrency=_env_int(
            "GRAMPS_MCP_ABUSE_IP_CONCURRENCY", 32, 0, 10_000
        ),
        user_budget_per_hour=_env_int(
            "GRAMPS_MCP_ABUSE_USER_BUDGET_PER_HOUR", 2000, 0, 100_000_000
        ),
        max_keys=_env_int(
            "GRAMPS_MCP_ABUSE_MAX_KEYS", 4096, 1, 1_000_000
        ),
        key_ttl=_env_float(
            "GRAMPS_MCP_ABUSE_KEY_TTL", 3600.0, 1.0, 604800.0
        ),
        trusted_proxies=_env_csv("GRAMPS_MCP_TRUSTED_PROXIES"),
    )


@dataclass(frozen=True, slots=True)
class IdentityConfig:
    """Identity/tenant mode configuration.

    ``local`` preserves the v0.7.0 single-user behavior. ``per-user`` requires
    an authenticated, stable ``(issuer, subject)`` and per-user Gramps
    credentials. ``service`` uses explicitly configured service credentials
    and keeps the caller only as an audit actor when a stable subject exists.
    """

    mode: str = "local"
    service_principal: str = "service:local"
    tree_id: str | None = None
    client_pool_max: int = 32
    client_pool_idle_ttl: float = 300.0
    client_pool_reaper_interval: float = 30.0


def monitor_supervisor_enabled() -> bool:
    """Return the WS2b opt-in without loading credential-dependent Settings.

    ``build_server`` needs this gate for non-serving consumers (tool-docs)
    and for callers that supply an explicit identity/credential provider.
    """

    _load_env_file()
    return _env_bool("GRAMPS_MCP_MONITOR_SUPERVISOR_ENABLED", False)


def identity_config() -> IdentityConfig:
    """Return the validated identity/tenant configuration."""

    _load_env_file()
    mode = (
        os.environ.get("GRAMPS_MCP_IDENTITY_MODE", "local").strip().lower()
        or "local"
    )
    if mode not in IDENTITY_MODES:
        raise ValueError(
            "GRAMPS_MCP_IDENTITY_MODE must be local, per-user, or service"
        )
    service_principal = (
        os.environ.get("GRAMPS_MCP_SERVICE_PRINCIPAL", "service:local").strip()
        or "service:local"
    )
    if not service_principal.startswith("service:") or not (
        service_principal[len("service:") :]
        .replace("-", "")
        .replace("_", "")
        .replace(".", "")
        .isalnum()
    ):
        raise ValueError(
            "GRAMPS_MCP_SERVICE_PRINCIPAL must have the form service:<name> "
            "using letters, digits, dot, dash, or underscore"
        )
    tree_id = (
        os.environ.get("GRAMPS_MCP_TREE_ID")
        or os.environ.get("GRAMPS_MCP_SEMANTIC_TREE_ID")
        or ""
    ).strip() or None
    return IdentityConfig(
        mode=mode,
        service_principal=service_principal,
        tree_id=tree_id,
        client_pool_max=_env_int("GRAMPS_MCP_CLIENT_POOL_MAX", 32, 1, 1024),
        client_pool_idle_ttl=_env_float(
            "GRAMPS_MCP_CLIENT_POOL_IDLE_TTL", 300.0, 1.0, 86400.0
        ),
        client_pool_reaper_interval=_env_float(
            "GRAMPS_MCP_CLIENT_POOL_REAPER_INTERVAL", 30.0, 1.0, 3600.0
        ),
    )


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
    toolsets: frozenset[str] = frozenset({"essential"})
    client_profile: str | None = None
    toolset_source: str = "default"
    base_toolsets: frozenset[str] = frozenset({"essential"})
    enable_admin: bool = False
    audit_log: Path | None = None
    download_dir: Path | None = None
    http_token: str | None = field(default=None, repr=False)
    http_issuer_url: str = "http://127.0.0.1:8000"
    http_resource_url: str = "http://127.0.0.1:8000"
    http_introspection_url: str | None = None
    http_introspection_client_id: str | None = None
    http_introspection_client_secret: str | None = field(default=None, repr=False)
    http_introspection_auth_method: str = "client_secret_basic"
    http_introspection_cache_ttl: float = 60.0
    http_introspection_timeout: float = 10.0
    http_required_scopes: tuple[str, ...] = ("gramps",)
    http_validate_token_resource: bool = False
    http_require_subject: bool = False
    http_jwt_enabled: bool = False
    http_oidc_discovery_url: str | None = None
    http_jwks_url: str | None = None
    http_jwt_algorithms: tuple[str, ...] = DEFAULT_JWT_ALGORITHMS
    http_jwt_audience: str | None = None
    http_jwt_clock_skew: float = 60.0
    http_jwks_cache_ttl: float = 300.0
    http_jwks_min_refresh_interval: float = 30.0
    http_jwks_negative_ttl: float = 30.0
    identity_mode: str = "local"
    service_principal: str = "service:local"
    client_pool_max: int = 32
    client_pool_idle_ttl: float = 300.0
    client_pool_reaper_interval: float = 30.0
    abuse_enabled: bool | None = None
    abuse_allow_unlimited: bool = False
    abuse_user_rate_per_minute: int = 60
    abuse_user_burst: int = 20
    abuse_user_concurrency: int = 4
    abuse_ip_rate_per_minute: int = 120
    abuse_ip_concurrency: int = 32
    abuse_user_budget_per_hour: int = 2000
    abuse_max_keys: int = 4096
    abuse_key_ttl: float = 3600.0
    trusted_proxies: tuple[str, ...] = ()
    credential_store_path: Path = field(
        default_factory=default_credential_store_path
    )
    credential_write_back: bool = True
    profile_name: str | None = None
    available_profiles: tuple[str, ...] = ()
    cache_ttl: float = 60.0
    cache_max_entries: int = 512
    cache_max_entry_bytes: int = 262144
    cache_max_bytes: int = 33554432
    max_concurrency: int = 4
    batch_max_items: int = 50
    otel_enabled: bool = False
    otel_service_name: str = "gramps-mcp"
    review_dir: Path = Path("~/.local/state/gramps-mcp/reviews")
    review_actor: str = "local"
    # WS7 shared collaboration.  ``auto`` means per-user mode uses the
    # tree-scoped SQLite store, while local and service modes stay on the
    # private JSON store unless sqlite is selected explicitly.
    collaboration_backend: str = "auto"
    collaboration_dir: Path | None = None
    collaboration_bootstrap_owner: str | None = None
    diff_dir: Path = Path("~/.local/state/gramps-mcp/diffs")
    diff_max_bytes: int = 64 * 1024 * 1024
    diff_max_records: int = 50_000
    diff_max_changes: int = 100_000
    diff_max_sessions: int = 1_000
    diff_max_apply_changes: int = 5_000
    diff_retention_days: int = 30
    diff_fuzzy_threshold: float = 0.82
    diff_auto_match_threshold: float = 0.93
    diff_match_margin: float = 0.05
    diff_max_candidates: int = 10
    diff_deletion_min_match_ratio: float = 0.8
    diff_allowed_profiles: tuple[str, ...] = ()
    diff_allow_deletions: bool = False
    write_journal: bool = True
    journal_dir: Path = field(default_factory=_default_journal_dir)
    journal_max_batches: int = 5000
    journal_retention_days: int = 30
    journal_max_batch_bytes: int = 16 * 1024 * 1024
    journal_max_snapshot_bytes: int = 128 * 1024 * 1024
    journal_max_operations: int = 1000
    journal_snapshot_mode: str = "full"
    journal_capture_transactions: bool = True
    journal_idempotency_days: int = 7
    write_auto_backup: str = "off"
    write_auto_backup_best_effort: bool = False
    write_auto_backup_timeout: float = 300.0
    data_dir: Path = field(default_factory=_default_data_dir)
    semantic_index_path: Path = field(
        default_factory=lambda: _default_data_dir() / "semantic.sqlite3"
    )
    semantic_index_path_explicit: bool = True
    semantic_tree_id: str | None = None
    semantic_include_private: bool = False
    embedding_api_url: str | None = None
    embedding_model: str | None = None
    embedding_api_key: str | None = field(default=None, repr=False)
    embedding_config_warning: str | None = None
    embedding_timeout: float = 60.0
    embedding_batch_size: int = 32
    semantic_page_size: int = 200
    semantic_max_objects_per_type: int = 25_000
    semantic_max_objects: int = 100_000
    semantic_max_chars_per_object: int = 20_000
    semantic_max_index_chars: int = 64_000_000
    semantic_max_embeddings: int = 20_000
    semantic_embedding_chars: int = 6_000
    monitor_db_path: Path = field(
        default_factory=lambda: _default_data_dir() / "monitor.sqlite3"
    )
    monitor_db_path_explicit: bool = True
    monitor_poll_interval: float = 60.0
    monitor_max_subscriptions: int = 100
    monitor_retention_events: int = 1000
    # Multi-user background monitoring is opt-in (WS2b).  The supervisor
    # owns one ChangeMonitor + MonitorStore per (tenant, user); local mode
    # keeps the existing lifespan monitor and ignores this setting.
    monitor_supervisor_enabled: bool = False
    monitor_supervisor_max_monitors: int = 256
    webhook_timeout: float = 10.0
    webhook_allowed_hosts: tuple[str, ...] = ()
    webhook_allow_private: bool = False
    privacy_mode: str = "off"
    privacy_include_private: bool = False
    privacy_living: str = "exclude_all"
    privacy_years_after_death: int = 0
    privacy_tool_modes: dict[str, str] = field(default_factory=dict)
    privacy_max_lookups: int = 100
    privacy_timeout: float = 10.0
    privacy_audit_log: Path | None = None

    def monitor_path_for_tree(self, tree_id: str) -> Path:
        """Return the monitor DB path for a resolved Gramps tree.

        Mirrors the semantic index identity scheme: an explicitly configured
        path is used as-is, otherwise the API URL, account, and tree are
        digested into the filename so two trees never share a monitor DB.
        """

        if self.monitor_db_path_explicit:
            return self.monitor_db_path
        if self.semantic_tree_id and tree_id == self.semantic_tree_id:
            return self.monitor_db_path
        account = account_identity(
            self.username, self.access_token, self.refresh_token
        )
        digest = hashlib.sha256(
            f"{self.api_url}\n{account}\n{tree_id}".encode("utf-8")
        ).hexdigest()[:16]
        base = self.monitor_db_path
        return base.with_name(f"{base.stem}-{digest}{base.suffix}")

    @property
    def has_credentials(self) -> bool:
        return bool(
            self.access_token
            or self.refresh_token
            or (self.username and self.password)
        )

    @property
    def embeddings_configured(self) -> bool:
        return bool(self.embedding_api_url and self.embedding_model)

    @property
    def cache_enabled(self) -> bool:
        return (
            self.cache_ttl > 0
            and self.cache_max_entries > 0
            and self.cache_max_entry_bytes > 0
            and self.cache_max_bytes > 0
        )

    @property
    def http_auth_mode(self) -> str:
        methods: list[str] = []
        if self.http_token:
            methods.append("static")
        if self.http_introspection_url:
            methods.append("introspection")
        if self.http_jwt_enabled:
            methods.append("jwt")
        return "+".join(methods) if methods else "none"


def privacy_config(settings: Settings | None = None) -> Any:
    """Return the validated server-wide privacy configuration.

    Imported lazily to avoid a config/client/shared import cycle.  The
    returned :class:`gramps_mcp.privacy_mode.ServerPrivacy` is immutable and
    safe to share across requests.
    """

    from .privacy_mode import ServerPrivacy

    return ServerPrivacy.from_settings(
        settings if settings is not None else load_settings()
    )


def load_settings(profile: str | None = None) -> Settings:
    """Load settings from the environment and an optional mode-0600 env file.

    Environment variables win over the file. The default file location is
    ~/.config/gramps-mcp/gramps.env; set GRAMPS_MCP_CONFIG to override it.

    A named connection profile, when selected, supplies the connection fields.
    Server-wide settings still come from the environment.
    """

    from .client_profiles import resolve_tool_selection
    from .profiles import load_profile_registry, validate_api_url

    config_path = _load_env_file()
    identity_cfg = identity_config()
    abuse_cfg = abuse_config()
    # Validate server-wide privacy configuration at startup.  Unknown modes,
    # unknown per-tool overrides, and write/admin overrides are rejected here
    # so a bad deployment cannot silently weaken enforcement.
    from .privacy_mode import ServerPrivacy

    privacy = ServerPrivacy.from_env()
    writes_value = _env_bool("GRAMPS_MCP_ENABLE_WRITES", False)
    admin_value = _env_bool("GRAMPS_MCP_ENABLE_ADMIN", False)
    tool_selection = resolve_tool_selection(
        writes_enabled=writes_value,
        admin_enabled=admin_value,
    )
    registry = load_profile_registry()
    if registry.permission_warning:
        logging.getLogger(__name__).warning(registry.permission_warning)
    requested_profile = (
        profile or os.environ.get("GRAMPS_MCP_PROFILE") or ""
    ).strip()
    selected_profile = None
    if requested_profile:
        selected_profile = registry.get(requested_profile)
        if selected_profile is None:
            if not registry.profiles and not (
                registry.source and registry.source.is_file()
            ):
                raise ValueError(
                    f"Profile {requested_profile!r} was requested, but no "
                    f"profile file was found at {registry.source}."
                )
            available = ", ".join(registry.names) or "(none)"
            raise ValueError(
                f"Unknown profile {requested_profile!r}. "
                f"Available profiles: {available}."
            )
    elif registry.default:
        selected_profile = registry.get(registry.default)

    profile_name = None
    if selected_profile is not None:
        profile_name = selected_profile.name
        if not selected_profile.has_credentials:
            raise ValueError(
                f"Profile {selected_profile.name!r} in {registry.source} has "
                "no credentials. Set username/password or an access/refresh "
                "token for that profile."
            )
        api_url = selected_profile.api_url
        username_value = selected_profile.username
        password_value = selected_profile.password
        access_token_value = selected_profile.access_token
        refresh_token_value = selected_profile.refresh_token
        timeout_value = selected_profile.timeout
    else:
        api_url = os.environ.get(
            "GRAMPS_API_URL", "http://localhost:5001"
        ).rstrip("/")
        username_value = os.environ.get("GRAMPS_USERNAME")
        password_value = os.environ.get("GRAMPS_PASSWORD")
        access_token_value = os.environ.get(
            "GRAMPS_ACCESS_TOKEN"
        ) or os.environ.get("GRAMPS_API_TOKEN")
        refresh_token_value = os.environ.get("GRAMPS_REFRESH_TOKEN")
        timeout_value = float(os.environ.get("GRAMPS_MCP_TIMEOUT", "30"))

    api_url = validate_api_url(api_url, label="GRAMPS_API_URL")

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
    auth_config = http_auth_config()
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
    collaboration_backend = (
        os.environ.get("GRAMPS_MCP_COLLABORATION_BACKEND", "auto")
        .strip()
        .lower()
        or "auto"
    )
    if collaboration_backend not in {"auto", "file", "sqlite"}:
        raise ValueError(
            "GRAMPS_MCP_COLLABORATION_BACKEND must be auto, file, or sqlite"
        )
    collaboration_dir_value = os.environ.get("GRAMPS_MCP_COLLABORATION_DIR")
    collaboration_dir = (
        Path(collaboration_dir_value).expanduser()
        if collaboration_dir_value
        else None
    )
    collaboration_bootstrap_owner = (
        os.environ.get("GRAMPS_MCP_COLLABORATION_BOOTSTRAP_OWNER") or ""
    ).strip() or None
    diff_dir_value = os.environ.get("GRAMPS_MCP_DIFF_DIR")
    if diff_dir_value:
        diff_dir = Path(diff_dir_value).expanduser()
    else:
        diff_state_home = Path(
            os.environ.get("XDG_STATE_HOME", "~/.local/state")
        ).expanduser()
        diff_dir = diff_state_home / "gramps-mcp" / "diffs"

    data_dir_value = os.environ.get("GRAMPS_MCP_DATA_DIR")
    data_dir = (
        Path(data_dir_value).expanduser()
        if data_dir_value
        else _default_data_dir()
    )
    tree_id_value = (
        os.environ.get("GRAMPS_MCP_TREE_ID")
        or os.environ.get("GRAMPS_MCP_SEMANTIC_TREE_ID")
        or ""
    ).strip()
    semantic_tree_id = tree_id_value or None

    index_path_value = os.environ.get("GRAMPS_MCP_SEMANTIC_INDEX_PATH")
    if index_path_value:
        semantic_index_path = Path(index_path_value).expanduser()
    else:
        # Include the account as well as the server in the base filename. When
        # a tree is configured explicitly, include it now; otherwise the
        # runtime appends the tree ID resolved through the API.
        account = account_identity(
            username_value, access_token_value, refresh_token_value
        )
        identity = f"{api_url}\n{account}"
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
        if semantic_tree_id:
            tree_digest = hashlib.sha256(
                f"{identity}\n{semantic_tree_id}".encode("utf-8")
            ).hexdigest()[:16]
            semantic_index_path = (
                data_dir / f"semantic-{digest}-{tree_digest}.sqlite3"
            )
        else:
            semantic_index_path = data_dir / f"semantic-{digest}.sqlite3"

    monitor_db_value = os.environ.get("GRAMPS_MCP_MONITOR_DB")
    if monitor_db_value:
        monitor_db_path = Path(monitor_db_value).expanduser()
        monitor_db_path_explicit = True
    else:
        account = account_identity(
            username_value, access_token_value, refresh_token_value
        )
        identity = f"{api_url}\n{account}"
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
        if semantic_tree_id:
            tree_digest = hashlib.sha256(
                f"{identity}\n{semantic_tree_id}".encode("utf-8")
            ).hexdigest()[:16]
            monitor_db_path = (
                data_dir / f"monitor-{digest}-{tree_digest}.sqlite3"
            )
        else:
            monitor_db_path = data_dir / f"monitor-{digest}.sqlite3"
        monitor_db_path_explicit = False
    monitor_allowed_hosts = tuple(
        host.lower() for host in _env_csv("GRAMPS_MCP_WEBHOOK_ALLOWED_HOSTS")
    )

    journal_dir_value = os.environ.get("GRAMPS_MCP_JOURNAL_DIR")
    journal_dir = (
        Path(journal_dir_value).expanduser()
        if journal_dir_value
        else _default_journal_dir()
    )
    journal_snapshot_mode = (
        os.environ.get("GRAMPS_MCP_JOURNAL_SNAPSHOT_MODE", "full")
        .strip()
        .lower()
        or "full"
    )
    if journal_snapshot_mode not in {"full", "metadata"}:
        raise ValueError(
            "GRAMPS_MCP_JOURNAL_SNAPSHOT_MODE must be 'full' or 'metadata'"
        )
    write_auto_backup = (
        os.environ.get("GRAMPS_MCP_WRITE_AUTO_BACKUP", "off").strip().lower()
        or "off"
    )
    if write_auto_backup not in {"off", "destructive", "all"}:
        raise ValueError(
            "GRAMPS_MCP_WRITE_AUTO_BACKUP must be off, destructive, or all"
        )

    embedding_url = os.environ.get("GRAMPS_MCP_EMBEDDING_API_URL")
    embedding_url = embedding_url.strip().rstrip("/") if embedding_url else None
    if embedding_url:
        parsed = urlsplit(embedding_url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.username
            or parsed.password
        ):
            raise ValueError(
                "GRAMPS_MCP_EMBEDDING_API_URL must be an http(s) URL without "
                "embedded credentials"
            )
    embedding_model = os.environ.get("GRAMPS_MCP_EMBEDDING_MODEL")
    embedding_model = embedding_model.strip() if embedding_model else None
    embedding_warning = None
    if bool(embedding_url) != bool(embedding_model):
        embedding_warning = (
            "Semantic embeddings are disabled: set both "
            "GRAMPS_MCP_EMBEDDING_API_URL and GRAMPS_MCP_EMBEDDING_MODEL."
        )

    settings = Settings(
        api_url=api_url,
        username=username_value,
        password=password_value,
        access_token=access_token_value,
        refresh_token=refresh_token_value,
        enable_writes=writes_value,
        timeout=timeout_value,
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
        toolsets=tool_selection.toolsets,
        client_profile=tool_selection.profile_name,
        toolset_source=tool_selection.source,
        base_toolsets=tool_selection.base_toolsets,
        enable_admin=admin_value,
        audit_log=audit_log,
        download_dir=download_dir,
        http_token=auth_config.token,
        http_issuer_url=auth_config.issuer_url,
        http_resource_url=auth_config.resource_url,
        http_introspection_url=auth_config.introspection_url,
        http_introspection_client_id=auth_config.introspection_client_id,
        http_introspection_client_secret=(
            auth_config.introspection_client_secret
        ),
        http_introspection_auth_method=auth_config.introspection_auth_method,
        http_introspection_cache_ttl=auth_config.introspection_cache_ttl,
        http_introspection_timeout=auth_config.introspection_timeout,
        http_required_scopes=auth_config.required_scopes,
        http_validate_token_resource=auth_config.validate_token_resource,
        http_require_subject=auth_config.require_subject,
        http_jwt_enabled=auth_config.jwt_enabled,
        http_oidc_discovery_url=auth_config.oidc_discovery_url,
        http_jwks_url=auth_config.jwks_url,
        http_jwt_algorithms=auth_config.jwt_algorithms,
        http_jwt_audience=auth_config.jwt_audience,
        http_jwt_clock_skew=auth_config.jwt_clock_skew,
        http_jwks_cache_ttl=auth_config.jwks_cache_ttl,
        http_jwks_min_refresh_interval=(
            auth_config.jwks_min_refresh_interval
        ),
        http_jwks_negative_ttl=auth_config.jwks_negative_ttl,
        identity_mode=identity_cfg.mode,
        service_principal=identity_cfg.service_principal,
        client_pool_max=identity_cfg.client_pool_max,
        client_pool_idle_ttl=identity_cfg.client_pool_idle_ttl,
        client_pool_reaper_interval=identity_cfg.client_pool_reaper_interval,
        abuse_enabled=abuse_cfg.enabled,
        abuse_allow_unlimited=abuse_cfg.allow_unlimited,
        abuse_user_rate_per_minute=abuse_cfg.user_rate_per_minute,
        abuse_user_burst=abuse_cfg.user_burst,
        abuse_user_concurrency=abuse_cfg.user_concurrency,
        abuse_ip_rate_per_minute=abuse_cfg.ip_rate_per_minute,
        abuse_ip_concurrency=abuse_cfg.ip_concurrency,
        abuse_user_budget_per_hour=abuse_cfg.user_budget_per_hour,
        abuse_max_keys=abuse_cfg.max_keys,
        abuse_key_ttl=abuse_cfg.key_ttl,
        trusted_proxies=abuse_cfg.trusted_proxies,
        credential_store_path=default_credential_store_path(),
        credential_write_back=_env_bool(
            "GRAMPS_MCP_CREDENTIAL_WRITE_BACK", True
        ),
        profile_name=profile_name,
        available_profiles=registry.names,
        cache_ttl=_env_float("GRAMPS_MCP_CACHE_TTL", 60.0, 0.0, 86400.0),
        cache_max_entries=_env_int(
            "GRAMPS_MCP_CACHE_MAX_ENTRIES", 512, 0, 1_000_000
        ),
        cache_max_entry_bytes=_env_int(
            "GRAMPS_MCP_CACHE_MAX_ENTRY_BYTES", 262144, 0, 64 * 1024 * 1024
        ),
        cache_max_bytes=_env_int(
            "GRAMPS_MCP_CACHE_MAX_BYTES", 33554432, 0, 1024 * 1024 * 1024
        ),
        max_concurrency=_env_int("GRAMPS_MCP_MAX_CONCURRENCY", 4, 1, 32),
        batch_max_items=_env_int("GRAMPS_MCP_BATCH_MAX_ITEMS", 50, 1, 100),
        otel_enabled=_env_bool("GRAMPS_MCP_OTEL_ENABLED", False),
        otel_service_name=(
            os.environ.get("GRAMPS_MCP_OTEL_SERVICE_NAME", "gramps-mcp").strip()
            or "gramps-mcp"
        ),
        review_dir=review_dir,
        review_actor=review_actor,
        collaboration_backend=collaboration_backend,
        collaboration_dir=collaboration_dir,
        collaboration_bootstrap_owner=collaboration_bootstrap_owner,
        diff_dir=diff_dir,
        diff_max_bytes=_env_int(
            "GRAMPS_MCP_DIFF_MAX_BYTES", 64 * 1024 * 1024, 1, 1024**3
        ),
        diff_max_records=_env_int(
            "GRAMPS_MCP_DIFF_MAX_RECORDS", 50_000, 1, 1_000_000
        ),
        diff_max_changes=_env_int(
            "GRAMPS_MCP_DIFF_MAX_CHANGES", 100_000, 1, 1_000_000
        ),
        diff_max_sessions=_env_int(
            "GRAMPS_MCP_DIFF_MAX_SESSIONS", 1_000, 1, 100_000
        ),
        diff_max_apply_changes=_env_int(
            "GRAMPS_MCP_DIFF_MAX_APPLY_CHANGES", 5_000, 1, 100_000
        ),
        diff_retention_days=_env_int(
            "GRAMPS_MCP_DIFF_RETENTION_DAYS", 30, 0, 3650
        ),
        diff_fuzzy_threshold=_env_float(
            "GRAMPS_MCP_DIFF_FUZZY_THRESHOLD", 0.82, 0.0, 1.0
        ),
        diff_auto_match_threshold=_env_float(
            "GRAMPS_MCP_DIFF_AUTO_MATCH_THRESHOLD", 0.93, 0.0, 1.0
        ),
        diff_match_margin=_env_float(
            "GRAMPS_MCP_DIFF_MATCH_MARGIN", 0.05, 0.0, 1.0
        ),
        diff_max_candidates=_env_int(
            "GRAMPS_MCP_DIFF_MAX_CANDIDATES", 10, 1, 100
        ),
        diff_deletion_min_match_ratio=_env_float(
            "GRAMPS_MCP_DIFF_DELETION_MIN_MATCH_RATIO", 0.8, 0.0, 1.0
        ),
        diff_allowed_profiles=_env_csv("GRAMPS_MCP_DIFF_ALLOWED_PROFILES"),
        diff_allow_deletions=_env_bool(
            "GRAMPS_MCP_DIFF_ALLOW_DELETIONS", False
        ),
        write_journal=_env_bool("GRAMPS_MCP_WRITE_JOURNAL", True),
        journal_dir=journal_dir,
        journal_max_batches=_env_int(
            "GRAMPS_MCP_JOURNAL_MAX_BATCHES", 5000, 1, 1_000_000
        ),
        journal_retention_days=_env_int(
            "GRAMPS_MCP_JOURNAL_RETENTION_DAYS", 30, 0, 3650
        ),
        journal_max_batch_bytes=_env_int(
            "GRAMPS_MCP_JOURNAL_MAX_BATCH_BYTES",
            16 * 1024 * 1024,
            4096,
            1024**3,
        ),
        journal_max_snapshot_bytes=_env_int(
            "GRAMPS_MCP_JOURNAL_MAX_SNAPSHOT_BYTES",
            128 * 1024 * 1024,
            1024,
            1024**3,
        ),
        journal_max_operations=_env_int(
            "GRAMPS_MCP_JOURNAL_MAX_OPERATIONS", 1000, 1, 100_000
        ),
        journal_snapshot_mode=journal_snapshot_mode,
        journal_capture_transactions=_env_bool(
            "GRAMPS_MCP_JOURNAL_CAPTURE_TRANSACTIONS", True
        ),
        journal_idempotency_days=_env_int(
            "GRAMPS_MCP_JOURNAL_IDEMPOTENCY_DAYS", 7, 0, 3650
        ),
        write_auto_backup=write_auto_backup,
        write_auto_backup_best_effort=_env_bool(
            "GRAMPS_MCP_WRITE_AUTO_BACKUP_BEST_EFFORT", False
        ),
        write_auto_backup_timeout=_env_float(
            "GRAMPS_MCP_WRITE_AUTO_BACKUP_TIMEOUT", 300.0, 1.0, 3600.0
        ),
        data_dir=data_dir,
        semantic_index_path=semantic_index_path,
        semantic_index_path_explicit=bool(index_path_value),
        semantic_tree_id=semantic_tree_id,
        semantic_include_private=_env_bool(
            "GRAMPS_MCP_SEMANTIC_INCLUDE_PRIVATE", False
        ),
        embedding_api_url=embedding_url,
        embedding_model=embedding_model,
        embedding_api_key=os.environ.get("GRAMPS_MCP_EMBEDDING_API_KEY") or None,
        embedding_config_warning=embedding_warning,
        embedding_timeout=_env_float(
            "GRAMPS_MCP_EMBEDDING_TIMEOUT", 60.0, 1.0, 600.0
        ),
        embedding_batch_size=_env_int(
            "GRAMPS_MCP_EMBEDDING_BATCH_SIZE", 32, 1, 256
        ),
        semantic_page_size=_env_int(
            "GRAMPS_MCP_SEMANTIC_PAGE_SIZE", 200, 10, 1000
        ),
        semantic_max_objects_per_type=_env_int(
            "GRAMPS_MCP_SEMANTIC_MAX_OBJECTS_PER_TYPE", 25_000, 1, 1_000_000
        ),
        semantic_max_objects=_env_int(
            "GRAMPS_MCP_SEMANTIC_MAX_OBJECTS", 100_000, 1, 5_000_000
        ),
        semantic_max_chars_per_object=_env_int(
            "GRAMPS_MCP_SEMANTIC_MAX_CHARS_PER_OBJECT", 20_000, 100, 1_000_000
        ),
        semantic_max_index_chars=_env_int(
            "GRAMPS_MCP_SEMANTIC_MAX_INDEX_CHARS", 64_000_000, 1_000, 2_000_000_000
        ),
        semantic_max_embeddings=_env_int(
            "GRAMPS_MCP_SEMANTIC_MAX_EMBEDDINGS", 20_000, 0, 1_000_000
        ),
        semantic_embedding_chars=_env_int(
            "GRAMPS_MCP_SEMANTIC_EMBEDDING_CHARS", 6_000, 100, 100_000
        ),
        monitor_db_path=monitor_db_path,
        monitor_db_path_explicit=monitor_db_path_explicit,
        monitor_poll_interval=_env_float(
            "GRAMPS_MCP_MONITOR_POLL_INTERVAL", 60.0, 0.0, 86400.0
        ),
        monitor_max_subscriptions=_env_int(
            "GRAMPS_MCP_MONITOR_MAX_SUBSCRIPTIONS", 100, 1, 1000
        ),
        monitor_retention_events=_env_int(
            "GRAMPS_MCP_MONITOR_RETENTION_EVENTS", 1000, 1, 1_000_000
        ),
        monitor_supervisor_enabled=_env_bool(
            "GRAMPS_MCP_MONITOR_SUPERVISOR_ENABLED", False
        ),
        monitor_supervisor_max_monitors=_env_int(
            "GRAMPS_MCP_MONITOR_SUPERVISOR_MAX_MONITORS", 256, 1, 4096
        ),
        webhook_timeout=_env_float(
            "GRAMPS_MCP_WEBHOOK_TIMEOUT", 10.0, 0.1, 120.0
        ),
        webhook_allowed_hosts=monitor_allowed_hosts,
        webhook_allow_private=_env_bool(
            "GRAMPS_MCP_WEBHOOK_ALLOW_PRIVATE", False
        ),
        privacy_mode=privacy.mode,
        privacy_include_private=privacy.policy.include_private,
        privacy_living=privacy.policy.living,
        privacy_years_after_death=privacy.policy.years_after_death,
        privacy_tool_modes=dict(privacy.tool_modes),
        privacy_max_lookups=privacy.max_lookups,
        privacy_timeout=privacy.timeout,
        privacy_audit_log=privacy.audit_log,
    )
    if not settings.has_credentials:
        if identity_cfg.mode == "local":
            raise ValueError(
                "No Gramps credentials configured. Set GRAMPS_USERNAME and "
                "GRAMPS_PASSWORD, or GRAMPS_ACCESS_TOKEN, in the environment or "
                f"{config_path}."
            )
        if identity_cfg.mode == "service":
            raise ValueError(
                "Service identity mode requires explicit Gramps service "
                "credentials. Set GRAMPS_USERNAME and GRAMPS_PASSWORD, or "
                "GRAMPS_ACCESS_TOKEN, in the environment or "
                f"{config_path}."
            )
        # Per-user mode resolves each caller's credentials from the encrypted
        # credential store; local environment credentials are not a fallback.
    return settings
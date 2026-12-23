from __future__ import annotations

import secrets

from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from pydantic import AnyHttpUrl


class StaticTokenVerifier(TokenVerifier):
    """Validate a single static bearer token for HTTP transport."""

    def __init__(self, expected_token: str):
        self._expected = expected_token

    async def verify_token(self, token: str) -> AccessToken | None:
        if not secrets.compare_digest(token, self._expected):
            return None
        return AccessToken(
            token=token,
            client_id="gramps-mcp",
            scopes=["gramps"],
        )


def build_http_auth(
    token: str, issuer_url: str, resource_url: str
) -> tuple[AuthSettings, TokenVerifier]:
    """Build MCP auth settings for a static bearer token."""

    settings = AuthSettings(
        issuer_url=AnyHttpUrl(issuer_url),
        resource_server_url=AnyHttpUrl(resource_url),
        required_scopes=["gramps"],
        validate_token_resource=False,
    )
    return settings, StaticTokenVerifier(token)
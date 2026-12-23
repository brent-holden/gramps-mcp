"""Secret/private/payload redaction for persisted eval artifacts."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Mapping

SECRET_ENV_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD")
MIN_SECRET_LENGTH = 8
PAYLOAD_KEYS = frozenset({"data", "objects", "plans"})

_AUTH_RE = re.compile(
    r"(?i)\b(authorization\s*[:=]\s*)(?:bearer\s+)?[A-Za-z0-9._~+/=-]{6,}"
)
_API_KEY_RE = re.compile(
    r"(?i)\b(x-api-key\s*[:=]\s*)[A-Za-z0-9._~+/=-]{6,}"
)
_COOKIE_RE = re.compile(
    r"(?i)\b(cookie\s*[:=]\s*)[^\s;]{6,}(?:;[^\s]*)?"
)
_BEARER_RE = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{8,}")


@dataclass
class Redactor:
    secrets: list[str] = field(default_factory=list)
    private_markers: list[str] = field(default_factory=list)
    include_payloads: bool = False
    max_event_chars: int = 20000

    @classmethod
    def from_env(
        cls,
        *,
        private_markers: list[str] | None = None,
        include_payloads: bool = False,
        max_event_chars: int = 20000,
        env: Mapping[str, str] | None = None,
    ) -> "Redactor":
        source = env if env is not None else os.environ
        secrets: set[str] = set()
        for name, value in source.items():
            if not value or len(value) < MIN_SECRET_LENGTH:
                continue
            upper = name.upper()
            if any(marker in upper for marker in SECRET_ENV_MARKERS):
                secrets.add(value)
        return cls(
            secrets=sorted(secrets, key=len, reverse=True),
            private_markers=list(private_markers or []),
            include_payloads=include_payloads,
            max_event_chars=max_event_chars,
        )

    def with_private_markers(self, markers: list[str]) -> "Redactor":
        """Return a copy with additional scenario private markers."""

        merged = list(dict.fromkeys([*self.private_markers, *markers]))
        return Redactor(
            secrets=list(self.secrets),
            private_markers=merged,
            include_payloads=self.include_payloads,
            max_event_chars=self.max_event_chars,
        )

    def redact_text(self, text: str) -> str:
        result = text
        for secret in self.secrets:
            if secret:
                result = result.replace(secret, "[REDACTED]")
        result = _AUTH_RE.sub(r"\1Bearer [REDACTED]", result)
        result = _API_KEY_RE.sub(r"\1[REDACTED]", result)
        result = _COOKIE_RE.sub(r"\1[REDACTED]", result)
        result = _BEARER_RE.sub(r"\1[REDACTED]", result)
        for marker in self.private_markers:
            if marker:
                result = re.sub(
                    re.escape(marker), "[PRIVATE]", result, flags=re.IGNORECASE
                )
        if len(result) > self.max_event_chars:
            result = result[: self.max_event_chars] + "…[truncated]"
        return result

    def redact_obj(
        self,
        value: Any,
        *,
        key: str | None = None,
        _in_schema: bool = False,
    ) -> Any:
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, dict):
            is_schema = isinstance(value.get("properties"), dict) and (
                value.get("type") == "object"
                or "$schema" in value
                or "additionalProperties" in value
            )
            child_in_schema = _in_schema or is_schema
            output: dict[str, Any] = {}
            for child_key, child in value.items():
                if (
                    not self.include_payloads
                    and not child_in_schema
                    and child_key in PAYLOAD_KEYS
                    and isinstance(child, (dict, list))
                ):
                    output[child_key] = self._summarize_payload(child)
                else:
                    output[child_key] = self.redact_obj(
                        child,
                        key=str(child_key),
                        _in_schema=child_in_schema,
                    )
            return output
        if isinstance(value, (list, tuple)):
            return [
                self.redact_obj(item, key=key, _in_schema=_in_schema)
                for item in value
            ]
        return value

    def redact_event(self, event: dict[str, Any]) -> dict[str, Any]:
        redacted = self.redact_obj(event)
        assert isinstance(redacted, dict)
        return redacted

    @staticmethod
    def _summarize_payload(value: Any) -> dict[str, Any]:
        encoded = json.dumps(value, sort_keys=True, default=str).encode("utf-8")
        if isinstance(value, dict):
            shape = f"object with {len(value)} keys"
        else:
            shape = f"array with {len(value)} items"
        return {
            "_summary": shape,
            "sha256": hashlib.sha256(encoded).hexdigest()[:16],
            "bytes": len(encoded),
        }


def redact_text(text: str, **kwargs: Any) -> str:
    return Redactor(**kwargs).redact_text(text)
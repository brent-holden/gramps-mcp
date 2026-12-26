"""Opt-in AI provider interface with strict, privacy-guarded JSON output.

Research intelligence is disabled by default.  Nothing in this module performs
network I/O: the only built-in provider is a deterministic scripted provider
used by tests, evals, and local dry runs.  Live providers remain external and
must be injected explicitly.

Safety properties:

* ``GRAMPS_MCP_RESEARCH_AI`` must be truthy (or a provider must be injected)
  before a provider is called.
* Every provider call has a bounded timeout and bounded prompt/output sizes.
* Prompts are passed through :func:`gramps_mcp.privacy_mode.guard_ai_prompt`
  so private/living records and configured markers never leave the process.
* Responses must satisfy a strict JSON-schema subset and may only reference
  handles/citations that were present in the guarded prompt.  Unknown handles,
  missing citations, private markers, timeouts, and malformed output all raise
  an :class:`AIProviderError`; callers fall back to deterministic behavior.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol, runtime_checkable

AI_SCHEMA_VERSION = "gramps-mcp.ai-provider/v1"

DEFAULT_TIMEOUT_SECONDS = 5.0
MIN_TIMEOUT_SECONDS = 0.05
MAX_TIMEOUT_SECONDS = 60.0
DEFAULT_MAX_PROMPT_CHARS = 64_000
DEFAULT_MAX_OUTPUT_CHARS = 64_000

_TRUTHY = frozenset({"1", "true", "yes", "on", "enabled"})
_FALSY = frozenset({"0", "false", "no", "off", "disabled", ""})


class AIProviderError(RuntimeError):
    """Base class for provider failures that must trigger fallback."""


class AIDisabledError(AIProviderError):
    """Raised when AI is requested while the opt-in flag is off."""


class AIProviderUnavailable(AIProviderError):
    """Raised when no usable provider is configured."""


class AITimeoutError(AIProviderError):
    """Raised when a provider exceeds its deadline."""


class AIOutputError(AIProviderError):
    """Raised when provider output is malformed or too large."""


class AIValidationError(AIOutputError):
    """Raised when provider output does not satisfy the requested schema."""


class AIPrivacyError(AIOutputError):
    """Raised when provider output leaks private data or invents handles."""


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in _TRUTHY:
        return True
    if value in _FALSY:
        return False
    return default


def _env_float(name: str, default: float, minimum: float, maximum: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, value))


def research_ai_enabled() -> bool:
    """Return whether the research-AI surface is explicitly enabled."""

    return _env_bool("GRAMPS_MCP_RESEARCH_AI", False)


def learning_enabled() -> bool:
    """Return whether learned match weights may be consumed."""

    return _env_bool("GRAMPS_MCP_LEARNING", False)


@dataclass(frozen=True, slots=True)
class AIProviderConfig:
    """Bounded provider configuration."""

    enabled: bool = False
    provider: str = "scripted"
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_prompt_chars: int = DEFAULT_MAX_PROMPT_CHARS
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS

    @classmethod
    def from_env(cls) -> "AIProviderConfig":
        return cls(
            enabled=research_ai_enabled(),
            provider=(os.environ.get("GRAMPS_MCP_RESEARCH_AI_PROVIDER") or "scripted")
            .strip()
            .lower(),
            timeout_seconds=_env_float(
                "GRAMPS_MCP_RESEARCH_AI_TIMEOUT",
                DEFAULT_TIMEOUT_SECONDS,
                MIN_TIMEOUT_SECONDS,
                MAX_TIMEOUT_SECONDS,
            ),
            max_prompt_chars=int(
                _env_float(
                    "GRAMPS_MCP_RESEARCH_AI_MAX_PROMPT_CHARS",
                    DEFAULT_MAX_PROMPT_CHARS,
                    1_000,
                    500_000,
                )
            ),
            max_output_chars=int(
                _env_float(
                    "GRAMPS_MCP_RESEARCH_AI_MAX_OUTPUT_CHARS",
                    DEFAULT_MAX_OUTPUT_CHARS,
                    1_000,
                    500_000,
                )
            ),
        )


@dataclass(frozen=True, slots=True)
class AIRequest:
    """One schema-bound provider request.

    ``context`` must already be limited to data the caller is allowed to send;
    :class:`AIClient` applies a second privacy pass before invoking a provider.
    """

    task: str
    instruction: str
    context: Mapping[str, Any]
    schema: Mapping[str, Any]
    allowed_handles: frozenset[str] = frozenset()
    allowed_citations: frozenset[str] = frozenset()
    private_markers: tuple[str, ...] = ()
    blocked_handles: frozenset[str] = frozenset()
    living_handles: frozenset[str] = frozenset()
    policy: Any = None
    require_citations: bool = True
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def prompt_payload(self) -> dict[str, Any]:
        return {
            "schema": AI_SCHEMA_VERSION,
            "task": self.task,
            "instruction": self.instruction,
            "context": self.context,
        }

    def prompt_text(self) -> str:
        return json.dumps(
            self.prompt_payload(), sort_keys=True, ensure_ascii=False, default=str
        )


@dataclass(frozen=True, slots=True)
class AIResult:
    """Validated provider output plus non-sensitive accounting."""

    payload: Any
    provider: str
    model: str
    warnings: tuple[str, ...] = ()
    prompt_chars: int = 0
    output_chars: int = 0


@runtime_checkable
class AIProvider(Protocol):
    """Minimal async provider protocol."""

    name: str
    model: str

    async def generate_json(self, request: AIRequest) -> Any: ...


ScriptedHandler = Callable[[AIRequest], Any]


class ScriptedAIProvider:
    """Deterministic provider backed by a Python callable.

    The callable may be sync or async and receives the fully privacy-guarded
    request.  It is intentionally unable to perform network I/O itself.
    """

    name = "scripted"

    def __init__(
        self, handler: ScriptedHandler, *, model: str = "scripted-v1"
    ) -> None:
        if not callable(handler):
            raise TypeError("handler must be callable")
        self._handler = handler
        self.model = model

    async def generate_json(self, request: AIRequest) -> Any:
        # Run synchronous handlers off the event loop so the timeout can
        # actually fire; async handlers return a coroutine that is awaited
        # here after the thread hop.
        result = await asyncio.to_thread(self._handler, request)
        if inspect.isawaitable(result):
            result = await result
        return result


class UnavailableAIProvider:
    """Provider that always fails; used for unsupported configured names."""

    name = "unavailable"
    model = "unavailable"

    def __init__(self, reason: str) -> None:
        self.reason = reason

    async def generate_json(self, request: AIRequest) -> Any:
        raise AIProviderUnavailable(self.reason)


# ---------------------------------------------------------------------------
# Strict JSON-schema subset validation


_TYPE_CHECKS: dict[str, Callable[[Any], bool]] = {
    "object": lambda value: isinstance(value, dict),
    "array": lambda value: isinstance(value, list),
    "string": lambda value: isinstance(value, str),
    "number": lambda value: isinstance(value, (int, float))
    and not isinstance(value, bool),
    "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
    "boolean": lambda value: isinstance(value, bool),
    "null": lambda value: value is None,
}


def _walk_dicts(value: Any) -> Any:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_dicts(child)


def _citation_handles_in(value: Any) -> set[str]:
    found: set[str] = set()
    for item in _walk_dicts(value):
        for key in ("citation_handle", "citation_handles", "citation_list"):
            child = item.get(key)
            if isinstance(child, str):
                found.add(child)
            elif isinstance(child, list):
                for entry in child:
                    if isinstance(entry, str):
                        found.add(entry)
                    elif isinstance(entry, dict):
                        ref = entry.get("ref") or entry.get("handle")
                        if isinstance(ref, str):
                            found.add(ref)
        citations = item.get("citations")
        if isinstance(citations, list):
            for entry in citations:
                if isinstance(entry, str):
                    found.add(entry)
                elif isinstance(entry, dict):
                    handle = entry.get("citation_handle")
                    if isinstance(handle, str):
                        found.add(handle)
    return found


def _citations_for_dropped_records(
    context: Any, dropped_handles: set[str]
) -> set[str]:
    citations: set[str] = set()
    for item in _walk_dicts(context):
        handle = item.get("handle")
        source_handle = item.get("source_handle")
        if handle in dropped_handles or source_handle in dropped_handles:
            citations.update(_citation_handles_in(item))
            if isinstance(item.get("citation_handle"), str):
                citations.add(item["citation_handle"])
    return citations


def _markers_for_dropped_records(
    context: Any, dropped_handles: set[str]
) -> set[str]:
    markers: set[str] = set()

    def add_names(value: Any) -> None:
        if isinstance(value, str) and value:
            markers.add(value)
        elif isinstance(value, dict):
            for child in value.values():
                add_names(child)
        elif isinstance(value, list):
            for child in value:
                add_names(child)

    for item in _walk_dicts(context):
        if item.get("handle") not in dropped_handles:
            continue
        for key in (
            "name",
            "first_name",
            "given_name",
            "surname",
            "title",
            "text",
            "primary_name",
            "alternate_names",
        ):
            if key in item:
                add_names(item[key])
    return markers


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def validate_json_schema(
    instance: Any, schema: Mapping[str, Any], *, path: str = "$"
) -> None:
    """Validate ``instance`` against a strict JSON-schema subset.

    Supported keywords: type, properties, required, additionalProperties,
    items, enum, const, anyOf, oneOf, allOf, minLength, maxLength, pattern,
    minimum, maximum, minItems, maxItems.  Unsupported keywords are ignored
    so callers may attach annotations without breaking validation.
    """

    if not isinstance(schema, Mapping):
        raise AIValidationError(f"{path}: schema must be an object")

    if "const" in schema and instance != schema["const"]:
        raise AIValidationError(f"{path}: expected constant {schema['const']!r}")
    if "enum" in schema and instance not in schema["enum"]:
        raise AIValidationError(f"{path}: value {instance!r} is not in enum")

    any_of = schema.get("anyOf")
    if isinstance(any_of, list) and any_of:
        for option in any_of:
            try:
                validate_json_schema(instance, option, path=path)
            except AIValidationError:
                continue
            else:
                break
        else:
            raise AIValidationError(
                f"{path}: value does not match any anyOf option"
            )
    one_of = schema.get("oneOf")
    if isinstance(one_of, list) and one_of:
        matches = 0
        for option in one_of:
            try:
                validate_json_schema(instance, option, path=path)
            except AIValidationError:
                continue
            matches += 1
        if matches != 1:
            raise AIValidationError(
                f"{path}: value must match exactly one oneOf option "
                f"(matched {matches})"
            )
    all_of = schema.get("allOf")
    if isinstance(all_of, list):
        for option in all_of:
            validate_json_schema(instance, option, path=path)

    expected_type = schema.get("type")
    if isinstance(expected_type, str):
        check = _TYPE_CHECKS.get(expected_type)
        if check is None:
            raise AIValidationError(f"{path}: unsupported type {expected_type!r}")
        if not check(instance):
            raise AIValidationError(
                f"{path}: expected {expected_type}, got {_type_name(instance)}"
            )
    elif isinstance(expected_type, list):
        if not any(
            _TYPE_CHECKS.get(str(item), lambda _value: False)(instance)
            for item in expected_type
        ):
            raise AIValidationError(
                f"{path}: expected one of {expected_type}, got {_type_name(instance)}"
            )

    if isinstance(instance, dict):
        properties = schema.get("properties")
        properties = properties if isinstance(properties, Mapping) else {}
        required = schema.get("required")
        if isinstance(required, list):
            for name in required:
                if name not in instance:
                    raise AIValidationError(f"{path}: missing required {name!r}")
        additional = schema.get("additionalProperties", True)
        for name, value in instance.items():
            child_path = f"{path}.{name}"
            if name in properties:
                validate_json_schema(value, properties[name], path=child_path)
            elif additional is False:
                raise AIValidationError(f"{path}: unexpected property {name!r}")
            elif isinstance(additional, Mapping):
                validate_json_schema(value, additional, path=child_path)

    if isinstance(instance, list):
        items = schema.get("items")
        min_items = schema.get("minItems")
        max_items = schema.get("maxItems")
        if isinstance(min_items, int) and len(instance) < min_items:
            raise AIValidationError(f"{path}: fewer than {min_items} items")
        if isinstance(max_items, int) and len(instance) > max_items:
            raise AIValidationError(f"{path}: more than {max_items} items")
        if isinstance(items, Mapping):
            for index, value in enumerate(instance):
                validate_json_schema(value, items, path=f"{path}[{index}]")

    if isinstance(instance, str):
        min_length = schema.get("minLength")
        max_length = schema.get("maxLength")
        pattern = schema.get("pattern")
        if isinstance(min_length, int) and len(instance) < min_length:
            raise AIValidationError(f"{path}: string shorter than {min_length}")
        if isinstance(max_length, int) and len(instance) > max_length:
            raise AIValidationError(f"{path}: string longer than {max_length}")
        if isinstance(pattern, str) and re.search(pattern, instance) is None:
            raise AIValidationError(f"{path}: string does not match pattern")

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        minimum = schema.get("minimum")
        maximum = schema.get("maximum")
        if isinstance(minimum, (int, float)) and instance < minimum:
            raise AIValidationError(f"{path}: below minimum {minimum}")
        if isinstance(maximum, (int, float)) and instance > maximum:
            raise AIValidationError(f"{path}: above maximum {maximum}")


class AIClient:
    """Apply opt-in, privacy, timeout, and schema checks to one provider."""

    def __init__(
        self,
        provider: AIProvider | None,
        config: AIProviderConfig | None = None,
    ) -> None:
        self.provider = provider
        self.config = config or AIProviderConfig.from_env()

    async def generate(self, request: AIRequest) -> AIResult:
        if not self.config.enabled:
            raise AIDisabledError("research AI is disabled")
        if self.provider is None:
            raise AIProviderUnavailable("no AI provider is configured")

        from .privacy_mode import PrivacyLeakError, guard_ai_prompt

        try:
            guarded_context, prompt_report = guard_ai_prompt(
                request.context,
                policy=request.policy,
                private_handles=request.blocked_handles,
                living_handles=request.living_handles,
                private_markers=request.private_markers,
            )
        except PrivacyLeakError as exc:
            raise AIPrivacyError(f"prompt rejected: {exc}") from exc
        dropped_handles = set(prompt_report.get("omitted_handles") or ()) | set(
            prompt_report.get("redacted_handles") or ()
        )
        effective_handles = set(request.allowed_handles) - dropped_handles
        effective_citations = set(request.allowed_citations) - (
            _citations_for_dropped_records(request.context, dropped_handles)
        )
        effective_markers = set(request.private_markers) | (
            _markers_for_dropped_records(request.context, dropped_handles)
        )
        guarded_request = AIRequest(
            task=request.task,
            instruction=request.instruction,
            context=guarded_context,
            schema=request.schema,
            allowed_handles=frozenset(effective_handles),
            allowed_citations=frozenset(effective_citations),
            private_markers=tuple(sorted(effective_markers)),
            blocked_handles=request.blocked_handles,
            living_handles=request.living_handles,
            policy=request.policy,
            require_citations=request.require_citations,
            metadata=request.metadata,
        )
        prompt_text = guarded_request.prompt_text()
        if len(prompt_text) > self.config.max_prompt_chars:
            raise AIOutputError(
                f"prompt exceeds {self.config.max_prompt_chars} characters"
            )

        try:
            raw = await asyncio.wait_for(
                self.provider.generate_json(guarded_request),
                timeout=self.config.timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            raise AITimeoutError(
                f"provider exceeded {self.config.timeout_seconds:.2f}s"
            ) from exc
        except AIProviderError:
            raise
        except Exception as exc:
            raise AIProviderUnavailable(f"provider failed: {exc}") from exc

        try:
            output_text = json.dumps(raw, sort_keys=True, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise AIOutputError("provider output is not JSON serializable") from exc
        if len(output_text) > self.config.max_output_chars:
            raise AIOutputError(
                f"output exceeds {self.config.max_output_chars} characters"
            )
        validate_json_schema(raw, request.schema)

        from .privacy_mode import PrivacyLeakError, guard_ai_output

        try:
            guard_ai_output(
                raw,
                allowed_handles=effective_handles,
                allowed_citations=effective_citations,
                private_markers=tuple(sorted(effective_markers)),
                require_citations=request.require_citations,
            )
        except PrivacyLeakError as exc:
            raise AIPrivacyError(f"output rejected: {exc}") from exc

        warnings = tuple(prompt_report.get("warnings") or ())
        return AIResult(
            payload=raw,
            provider=getattr(self.provider, "name", "unknown"),
            model=getattr(self.provider, "model", "unknown"),
            warnings=warnings,
            prompt_chars=len(prompt_text),
            output_chars=len(output_text),
        )


_PROVIDER_OVERRIDE: AIProvider | None = None


def set_provider_override(provider: AIProvider | None) -> None:
    """Install a process-local provider (tests/evals); ``None`` clears it."""

    global _PROVIDER_OVERRIDE
    _PROVIDER_OVERRIDE = provider


def get_provider_override() -> AIProvider | None:
    return _PROVIDER_OVERRIDE


def resolve_provider(provider: AIProvider | None = None) -> AIProvider | None:
    """Resolve an explicitly supplied, overridden, or configured provider."""

    if provider is not None:
        return provider
    if _PROVIDER_OVERRIDE is not None:
        return _PROVIDER_OVERRIDE
    config = AIProviderConfig.from_env()
    if not config.enabled:
        return None
    if config.provider in {"scripted", "local", "default"}:
        from .research_intelligence import scripted_research_handler

        return ScriptedAIProvider(scripted_research_handler)
    return UnavailableAIProvider(
        f"provider {config.provider!r} is not available in this build"
    )


def ai_client(provider: AIProvider | None = None) -> AIClient:
    """Build a client, treating explicit provider injection as opt-in."""

    resolved = resolve_provider(provider)
    config = AIProviderConfig.from_env()
    if provider is not None or _PROVIDER_OVERRIDE is not None:
        config = AIProviderConfig(
            enabled=True,
            provider=config.provider,
            timeout_seconds=config.timeout_seconds,
            max_prompt_chars=config.max_prompt_chars,
            max_output_chars=config.max_output_chars,
        )
    return AIClient(resolved, config)


__all__ = [
    "AIClient",
    "AIDisabledError",
    "AIOutputError",
    "AIPrivacyError",
    "AIProvider",
    "AIProviderConfig",
    "AIProviderError",
    "AIProviderUnavailable",
    "AIRequest",
    "AIResult",
    "AITimeoutError",
    "AIValidationError",
    "AI_SCHEMA_VERSION",
    "ScriptedAIProvider",
    "UnavailableAIProvider",
    "ai_client",
    "get_provider_override",
    "learning_enabled",
    "research_ai_enabled",
    "resolve_provider",
    "set_provider_override",
    "validate_json_schema",
]
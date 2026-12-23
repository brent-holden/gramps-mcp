from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator, Protocol, runtime_checkable

_BLOCKED_ATTRIBUTE_PARTS = (
    "token",
    "secret",
    "password",
    "authorization",
    "cookie",
    "query",
    "params",
    "arguments",
    "body",
    "content",
    "headers",
    "statement",
)


def _safe_attributes(attributes: dict[str, Any]) -> dict[str, str | int | float | bool]:
    """Keep low-cardinality primitives and drop anything payload-shaped."""

    safe: dict[str, str | int | float | bool] = {}
    for key, value in attributes.items():
        lowered = key.lower()
        if any(part in lowered for part in _BLOCKED_ATTRIBUTE_PARTS):
            continue
        if isinstance(value, bool):
            safe[key] = value
        elif isinstance(value, (str, int, float)):
            safe[key] = value
    return safe


@runtime_checkable
class Telemetry(Protocol):
    """Telemetry sink used by the server, client, and cache."""

    enabled: bool

    def tool_span(self, name: str) -> Any:
        ...

    def http_span(
        self,
        method: str,
        path: str,
        server_address: str,
        profile: str | None,
    ) -> Any:
        ...

    def set_attribute(self, span: Any, key: str, value: Any) -> None:
        ...

    def record_tool_call(
        self,
        name: str,
        outcome: str,
        duration: float,
        error_type: str | None = None,
    ) -> None:
        ...

    def record_http_request(
        self,
        method: str,
        status_code: int | None,
        duration: float,
        error_type: str | None = None,
    ) -> None:
        ...

    def record_cache_event(self, event: str) -> None:
        ...

    async def aclose(self) -> None:
        ...


class NullTelemetry:
    """No-op telemetry used unless OpenTelemetry is explicitly enabled."""

    enabled = False

    @contextmanager
    def tool_span(self, name: str) -> Iterator[None]:
        yield None

    @contextmanager
    def http_span(
        self,
        method: str,
        path: str,
        server_address: str,
        profile: str | None,
    ) -> Iterator[None]:
        yield None

    def set_attribute(self, span: Any, key: str, value: Any) -> None:
        return None

    def record_tool_call(
        self,
        name: str,
        outcome: str,
        duration: float,
        error_type: str | None = None,
    ) -> None:
        return None

    def record_http_request(
        self,
        method: str,
        status_code: int | None,
        duration: float,
        error_type: str | None = None,
    ) -> None:
        return None

    def record_cache_event(self, event: str) -> None:
        return None

    async def aclose(self) -> None:
        return None


class OTelTelemetry:
    """OpenTelemetry implementation with deliberately minimal attributes."""

    enabled = True

    def __init__(
        self,
        tracer: Any,
        meter: Any,
        *,
        providers: tuple[Any, ...] = (),
    ) -> None:
        self._tracer = tracer
        self._meter = meter
        self._providers = providers
        self._tool_calls = meter.create_counter(
            "gramps_mcp.tool.calls",
            description="MCP tool invocations",
        )
        self._tool_duration = meter.create_histogram(
            "gramps_mcp.tool.duration",
            unit="s",
            description="MCP tool invocation duration",
        )
        self._http_requests = meter.create_counter(
            "gramps_mcp.http.requests",
            description="Gramps Web HTTP requests",
        )
        self._http_duration = meter.create_histogram(
            "gramps_mcp.http.duration",
            unit="s",
            description="Gramps Web HTTP request duration",
        )
        self._cache_events = meter.create_counter(
            "gramps_mcp.cache.events",
            description="Response cache events",
        )

    @contextmanager
    def _span(self, name: str, attributes: dict[str, Any]) -> Iterator[Any]:
        safe = _safe_attributes(attributes)
        try:
            manager = self._tracer.start_as_current_span(
                name,
                attributes=safe,
                record_exception=False,
                set_status_on_exception=False,
            )
        except Exception:
            yield None
            return
        try:
            span = manager.__enter__()
        except Exception:
            yield None
            return
        try:
            yield span
        except BaseException as exc:
            try:
                span.set_attribute("error.type", type(exc).__name__)
            except Exception:
                pass
            try:
                manager.__exit__(type(exc), exc, exc.__traceback__)
            except Exception:
                pass
            raise
        else:
            try:
                manager.__exit__(None, None, None)
            except Exception:
                pass

    @contextmanager
    def tool_span(self, name: str) -> Iterator[Any]:
        with self._span("mcp.tool", {"mcp.tool.name": name}) as span:
            yield span

    @contextmanager
    def http_span(
        self,
        method: str,
        path: str,
        server_address: str,
        profile: str | None,
    ) -> Iterator[Any]:
        attributes: dict[str, Any] = {
            "http.request.method": method.upper(),
            "url.path": path,
            "server.address": server_address,
        }
        if profile:
            attributes["gramps.profile"] = profile
        with self._span("gramps.http.request", attributes) as span:
            yield span

    def set_attribute(self, span: Any, key: str, value: Any) -> None:
        if span is None:
            return
        safe = _safe_attributes({key: value})
        if not safe:
            return
        try:
            for safe_key, safe_value in safe.items():
                span.set_attribute(safe_key, safe_value)
        except Exception:
            pass

    def record_tool_call(
        self,
        name: str,
        outcome: str,
        duration: float,
        error_type: str | None = None,
    ) -> None:
        attributes: dict[str, Any] = {
            "mcp.tool.name": name,
            "mcp.tool.outcome": outcome,
        }
        if error_type:
            attributes["error.type"] = error_type
        safe = _safe_attributes(attributes)
        try:
            self._tool_calls.add(1, safe)
            self._tool_duration.record(max(duration, 0.0), safe)
        except Exception:
            pass

    def record_http_request(
        self,
        method: str,
        status_code: int | None,
        duration: float,
        error_type: str | None = None,
    ) -> None:
        status_class = f"{status_code // 100}xx" if status_code else "error"
        attributes: dict[str, Any] = {
            "http.request.method": method.upper(),
            "http.response.status_class": status_class,
        }
        if error_type:
            attributes["error.type"] = error_type
        safe = _safe_attributes(attributes)
        try:
            self._http_requests.add(1, safe)
            self._http_duration.record(max(duration, 0.0), safe)
        except Exception:
            pass

    def record_cache_event(self, event: str) -> None:
        safe = _safe_attributes({"event": event})
        try:
            self._cache_events.add(1, safe)
        except Exception:
            pass

    async def aclose(self) -> None:
        for provider in self._providers:
            shutdown = getattr(provider, "shutdown", None)
            if shutdown is None:
                continue
            try:
                shutdown()
            except Exception:
                pass


_telemetry: Telemetry | None = None


def _load_otel_types() -> tuple[Any, ...]:
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
        OTLPMetricExporter,
    )
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
        OTLPSpanExporter,
    )
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import (
        PeriodicExportingMetricReader,
    )
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    return (
        OTLPMetricExporter,
        OTLPSpanExporter,
        MeterProvider,
        PeriodicExportingMetricReader,
        Resource,
        TracerProvider,
        BatchSpanProcessor,
    )


def otel_dependencies_available() -> bool:
    """Return whether the full optional telemetry dependency set imports."""

    try:
        _load_otel_types()
    except ImportError:
        return False
    return True


def configure_telemetry(settings: Any) -> Telemetry:
    """Create the process-wide telemetry sink, if enabled.

    Disabled telemetry is a no-op and never imports the SDK. Enabling telemetry
    without the optional dependency fails with an actionable install message.
    """

    global _telemetry
    if _telemetry is not None:
        return _telemetry
    if not getattr(settings, "otel_enabled", False):
        _telemetry = NullTelemetry()
        return _telemetry

    try:
        (
            OTLPMetricExporter,
            OTLPSpanExporter,
            MeterProvider,
            PeriodicExportingMetricReader,
            Resource,
            TracerProvider,
            BatchSpanProcessor,
        ) = _load_otel_types()
    except ImportError as exc:
        raise RuntimeError(
            "OpenTelemetry is enabled but the SDK is not installed. "
            "Install gramps-web-mcp[otel]."
        ) from exc

    service_name = getattr(settings, "otel_service_name", "gramps-mcp")
    try:
        from . import __version__

        resource = Resource.create(
            {
                "service.name": service_name,
                "service.version": __version__,
            }
        )
        tracer_provider = TracerProvider(resource=resource)
        tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        metric_reader = PeriodicExportingMetricReader(OTLPMetricExporter())
        meter_provider = MeterProvider(
            resource=resource, metric_readers=[metric_reader]
        )
    except Exception as exc:
        raise RuntimeError(f"Could not initialize OpenTelemetry: {exc}") from exc

    _telemetry = OTelTelemetry(
        tracer_provider.get_tracer("gramps-mcp"),
        meter_provider.get_meter("gramps-mcp"),
        providers=(tracer_provider, meter_provider),
    )
    return _telemetry


async def shutdown_telemetry() -> None:
    """Flush and shut down the active telemetry sink, then reset it."""

    global _telemetry
    telemetry = _telemetry
    _telemetry = None
    if telemetry is None:
        return
    try:
        await telemetry.aclose()
    except Exception:
        pass


def reset_telemetry_for_tests() -> None:
    """Drop the process-wide sink without flushing it."""

    global _telemetry
    _telemetry = None
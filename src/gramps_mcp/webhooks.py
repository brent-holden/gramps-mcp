from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import socket
import ssl
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Sequence
from urllib.parse import urlsplit

import httpcore
import httpx

from .monitor_store import MonitorStore

WEBHOOK_SCHEMA = "gramps-mcp.change-event/v1"
RETRY_DELAYS = (30, 120, 600, 3600, 21600, 86400)
MAX_DELIVERY_ATTEMPTS = 10
MAX_CONCURRENT_DELIVERIES = 4
MAX_RESPONSE_BYTES = 4096
MAX_URL_LENGTH = 2048

Resolver = Callable[[str], Sequence[str]]


class WebhookValidationError(ValueError):
    """A webhook URL is unsafe or unsupported."""

    def __init__(self, message: str, *, transient: bool = False):
        super().__init__(message)
        self.transient = transient


class WebhookResolutionError(WebhookValidationError):
    """DNS resolution failed; the delivery may succeed on a later attempt."""

    def __init__(self, message: str):
        super().__init__(message, transient=True)


@dataclass(frozen=True, slots=True)
class WebhookTarget:
    url: str
    scheme: str
    host: str
    port: int
    addresses: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class WebhookDeliveryResult:
    status: str
    attempts: int
    next_attempt_at: float | None = None
    http_status: int | None = None
    error: str | None = None


def _now_iso(epoch: float | None = None) -> str:
    moment = time.time() if epoch is None else epoch
    return datetime.fromtimestamp(moment, timezone.utc).isoformat()


def resolve_host(host: str) -> list[str]:
    """Resolve a hostname to IP strings using the system resolver."""

    infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    addresses = {
        str(info[4][0]) for info in infos if info and info[4]
    }
    return sorted(addresses)


class PinnedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Connect to a pre-validated IP while preserving Host/SNI.

    The HTTP request still targets the original URL, so httpcore uses the
    original hostname for the Host header and TLS SNI/certificate checks.
    Only the socket destination is replaced, closing the DNS-rebinding
    window between validation and connection.
    """

    def __init__(
        self,
        address: str,
        *,
        backend: httpcore.AsyncNetworkBackend | None = None,
    ):
        self._address = address
        self._backend = backend or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> Any:
        return await self._backend.connect_tcp(
            self._address,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ) -> Any:
        return await self._backend.connect_unix_socket(
            path, timeout=timeout, socket_options=socket_options
        )

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


class _HttpcoreStream(httpx.AsyncByteStream):
    def __init__(self, stream: Any):
        self._stream = stream

    async def __aiter__(self):
        async for chunk in self._stream:
            yield chunk

    async def aclose(self) -> None:
        close = getattr(self._stream, "aclose", None)
        if close is not None:
            await close()


class PinnedHTTPTransport(httpx.AsyncBaseTransport):
    """HTTP transport that connects only to a validated IP address."""

    def __init__(
        self,
        address: str,
        *,
        ssl_context: Any = None,
        backend: httpcore.AsyncNetworkBackend | None = None,
    ):
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context or ssl.create_default_context(),
            network_backend=PinnedNetworkBackend(address, backend=backend),
            max_connections=MAX_CONCURRENT_DELIVERIES,
            max_keepalive_connections=MAX_CONCURRENT_DELIVERIES,
        )

    async def handle_async_request(
        self, request: httpx.Request
    ) -> httpx.Response:
        core_request = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        core_response = await self._pool.handle_async_request(core_request)
        return httpx.Response(
            status_code=core_response.status,
            headers=core_response.headers,
            stream=_HttpcoreStream(core_response.stream),
            extensions=core_response.extensions,
        )

    async def aclose(self) -> None:
        await self._pool.aclose()


def _host_allowed(host: str, port: int, allowed_hosts: Sequence[str]) -> bool:
    host = host.lower().rstrip(".")
    for raw in allowed_hosts:
        entry = raw.strip().lower().rstrip(".")
        if not entry:
            continue
        if entry.startswith("*."):
            suffix = entry[1:]
            if host.endswith(suffix) and host != suffix.lstrip("."):
                return True
            continue
        if entry.startswith("[") and "]" in entry:
            end = entry.index("]")
            entry_host = entry[1:end]
            remainder = entry[end + 1 :]
            if remainder:
                if not (
                    remainder.startswith(":")
                    and remainder[1:].isdigit()
                ):
                    continue
                try:
                    entry_port = int(remainder[1:])
                except ValueError:
                    continue
            else:
                entry_port = None
        elif entry.count(":") == 1:
            entry_host, _, port_text = entry.partition(":")
            if port_text and not port_text.isdigit():
                continue
            try:
                entry_port = int(port_text) if port_text else None
            except ValueError:
                continue
        else:
            entry_host, entry_port = entry, None
        if host == entry_host and (entry_port is None or entry_port == port):
            return True
    return False


def _is_public_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value.split("%")[0])
    except ValueError:
        return False
    if (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
        or not address.is_global
    ):
        return False
    return True


def _resolve_addresses(
    host: str, resolver: Resolver | None = None
) -> tuple[str, ...]:
    try:
        ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        pass
    else:
        return (host,)
    resolve = resolver or resolve_host
    try:
        addresses = tuple(str(item) for item in resolve(host))
    except Exception as exc:
        raise WebhookResolutionError(
            f"Could not resolve webhook host {host!r}"
        ) from exc
    if not addresses:
        raise WebhookResolutionError(
            f"Could not resolve webhook host {host!r}"
        )
    return addresses


def validate_webhook_url(
    url: str,
    *,
    allowed_hosts: Sequence[str] = (),
    allow_private: bool = False,
    resolver: Resolver | None = None,
) -> WebhookTarget:
    """Validate a webhook URL and its resolved destination.

    HTTPS is required except for localhost. Embedded credentials and
    fragments are rejected. Unless ``allow_private`` is true, every resolved
    address must be public; DNS failures fail closed.
    """

    if not isinstance(url, str) or not url or len(url) > MAX_URL_LENGTH:
        raise WebhookValidationError("Webhook URL is empty or too long")
    if url != url.strip() or any(ord(char) <= 0x20 for char in url):
        raise WebhookValidationError("Webhook URL contains whitespace")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise WebhookValidationError("Webhook URL is invalid") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise WebhookValidationError("Webhook URL must be an http(s) URL")
    if parsed.username or parsed.password:
        raise WebhookValidationError(
            "Webhook URL must not contain embedded credentials"
        )
    if parsed.fragment:
        raise WebhookValidationError("Webhook URL must not contain a fragment")
    host = parsed.hostname.lower().rstrip(".")
    effective_port = port or (443 if parsed.scheme == "https" else 80)
    if parsed.scheme == "http" and host not in {
        "localhost",
        "127.0.0.1",
        "::1",
    }:
        raise WebhookValidationError(
            "Webhook URL must use HTTPS unless it targets localhost"
        )
    if allowed_hosts and not _host_allowed(host, effective_port, allowed_hosts):
        raise WebhookValidationError(
            f"Webhook host {host!r} is not in the allowed-host list"
        )
    addresses: tuple[str, ...]
    if allow_private:
        # Private targets are explicitly allowed, so validation does not
        # require DNS. Delivery resolves the host to pin the socket.
        addresses = ()
    else:
        addresses = _resolve_addresses(host, resolver)
        rejected = [
            address for address in addresses
            if not _is_public_address(address)
        ]
        if rejected:
            raise WebhookValidationError(
                "Webhook destination resolves to a private, loopback, "
                "link-local, or otherwise non-public address"
            )
    return WebhookTarget(
        url=url,
        scheme=parsed.scheme,
        host=host,
        port=effective_port,
        addresses=tuple(addresses),
    )


def sign_webhook(secret: str, body: bytes) -> str:
    """Return the ``sha256=<hex>`` HMAC signature for a raw body."""

    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def webhook_headers(
    *,
    event_kind: str,
    delivery_id: str,
    timestamp: str,
    signature: str,
) -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "User-Agent": "gramps-mcp-webhook/1",
        "X-Gramps-MCP-Event": event_kind,
        "X-Gramps-MCP-Delivery": delivery_id,
        "X-Gramps-MCP-Timestamp": timestamp,
        "X-Gramps-MCP-Signature": signature,
    }


def retry_delay(attempts: int) -> int | None:
    """Return the delay after ``attempts`` failures, or None when dead."""

    if attempts >= MAX_DELIVERY_ATTEMPTS:
        return None
    index = min(max(attempts - 1, 0), len(RETRY_DELAYS) - 1)
    return RETRY_DELAYS[index]


def next_attempt_after(attempts: int, now: float | None = None) -> float | None:
    delay = retry_delay(attempts)
    if delay is None:
        return None
    return (time.time() if now is None else float(now)) + delay


def build_webhook_body(
    *,
    delivery_id: str,
    subscription_id: str,
    event: dict[str, Any],
    sent_at: str | None = None,
) -> bytes:
    payload = {
        "schema": WEBHOOK_SCHEMA,
        "delivery_id": delivery_id,
        "subscription_id": subscription_id,
        "sent_at": sent_at or _now_iso(),
        "event": event,
    }
    return json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")


async def _read_bounded(response: httpx.Response, limit: int) -> bytes:
    data = bytearray()
    async for chunk in response.aiter_bytes():
        if len(data) < limit:
            data.extend(chunk[: limit - len(data)])
        if len(data) >= limit:
            break
    return bytes(data)


async def deliver_webhook(
    *,
    url: str,
    secret: str,
    delivery_id: str,
    subscription_id: str,
    event: dict[str, Any],
    attempts: int = 0,
    timeout: float = 10.0,
    allowed_hosts: Sequence[str] = (),
    allow_private: bool = False,
    resolver: Resolver | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    now: float | None = None,
) -> WebhookDeliveryResult:
    """Deliver one event, returning the next delivery state.

    The delivery ID is stable across retries so receivers can deduplicate.
    """

    moment = time.time() if now is None else float(now)
    try:
        target = validate_webhook_url(
            url,
            allowed_hosts=allowed_hosts,
            allow_private=allow_private,
            resolver=resolver,
        )
    except WebhookValidationError as exc:
        if exc.transient:
            next_count = attempts + 1
            delay = retry_delay(next_count)
            return WebhookDeliveryResult(
                status="retry" if delay is not None else "dead",
                attempts=next_count,
                next_attempt_at=(
                    moment + delay if delay is not None else None
                ),
                error=str(exc)[:500],
            )
        return WebhookDeliveryResult(
            status="dead",
            attempts=attempts,
            error=str(exc)[:500],
        )

    effective_transport = transport
    if effective_transport is None:
        addresses = target.addresses
        if not addresses:
            try:
                addresses = _resolve_addresses(target.host, resolver)
            except WebhookValidationError as exc:
                next_count = attempts + 1
                delay = retry_delay(next_count)
                return WebhookDeliveryResult(
                    status="retry" if delay is not None else "dead",
                    attempts=next_count,
                    next_attempt_at=(
                        moment + delay if delay is not None else None
                    ),
                    error=str(exc)[:500],
                )
        # Pin the socket to the validated address; the request URL still
        # carries the original hostname for Host and TLS SNI/verification.
        address = addresses[attempts % len(addresses)]
        effective_transport = PinnedHTTPTransport(address)

    body = build_webhook_body(
        delivery_id=delivery_id,
        subscription_id=subscription_id,
        event=event,
        sent_at=_now_iso(moment),
    )
    timestamp = str(int(moment))
    signature = sign_webhook(secret or "", body)
    headers = webhook_headers(
        event_kind=str(event.get("kind") or ""),
        delivery_id=delivery_id,
        timestamp=timestamp,
        signature=signature,
    )
    next_attempt_count = attempts + 1
    try:
        async with httpx.AsyncClient(
            transport=effective_transport,
            follow_redirects=False,
            trust_env=False,
            timeout=timeout,
        ) as client:
            request = client.build_request(
                "POST", url, content=body, headers=headers
            )
            response = await client.send(request, stream=True)
            try:
                await _read_bounded(response, MAX_RESPONSE_BYTES)
            finally:
                await response.aclose()
    except Exception as exc:
        delay = retry_delay(next_attempt_count)
        return WebhookDeliveryResult(
            status="retry" if delay is not None else "dead",
            attempts=next_attempt_count,
            next_attempt_at=(moment + delay) if delay is not None else None,
            error=f"{type(exc).__name__}: {exc}"[:500],
        )

    if 200 <= response.status_code < 300:
        return WebhookDeliveryResult(
            status="delivered",
            attempts=next_attempt_count,
            http_status=response.status_code,
        )
    if response.status_code == 410:
        return WebhookDeliveryResult(
            status="disabled",
            attempts=next_attempt_count,
            http_status=response.status_code,
            error="Webhook endpoint returned 410 Gone",
        )
    delay = retry_delay(next_attempt_count)
    return WebhookDeliveryResult(
        status="retry" if delay is not None else "dead",
        attempts=next_attempt_count,
        next_attempt_at=(moment + delay) if delay is not None else None,
        http_status=response.status_code,
        error=f"Webhook endpoint returned HTTP {response.status_code}",
    )


async def deliver_due_webhooks(
    store: MonitorStore,
    *,
    now: float | None = None,
    limit: int = 100,
    timeout: float = 10.0,
    allowed_hosts: Sequence[str] = (),
    allow_private: bool = False,
    resolver: Resolver | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    lease_seconds: float | None = None,
    event_filter: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, int]:
    """Deliver due webhook rows with bounded concurrency.

    Deliveries for disabled subscriptions are marked dead rather than sent;
    re-enabling a subscription does not revive that stale backlog.
    """

    moment = time.time() if now is None else float(now)
    if lease_seconds is None:
        due = store.due_deliveries(moment, limit=limit)
    else:
        due = store.due_deliveries(
            moment, limit=limit, lease_seconds=lease_seconds
        )
    counts = {"attempted": 0, "delivered": 0, "retry": 0, "dead": 0, "disabled": 0}
    semaphore = asyncio.Semaphore(MAX_CONCURRENT_DELIVERIES)

    async def deliver(row: dict[str, Any]) -> None:
        async with semaphore:
            if not store.claim_delivery(row["id"]):
                return
            counts["attempted"] += 1
            subscription = store.get_subscription(row["subscription_id"])
            event = store.get_event(row["event_id"])
            if subscription is None:
                store.mark_delivery(
                    row["id"],
                    status="dead",
                    attempts=int(row["attempts"]),
                    last_error="Subscription no longer exists",
                )
                counts["dead"] += 1
                return
            if not subscription["enabled"]:
                # Disable is terminal for queued deliveries. Re-enabling
                # starts fresh; stale events are never flushed.
                store.mark_delivery(
                    row["id"],
                    status="dead",
                    attempts=int(row["attempts"]),
                    last_error="Subscription is disabled",
                )
                counts["dead"] += 1
                return
            if not subscription.get("webhook_url") or event is None:
                store.mark_delivery(
                    row["id"],
                    status="dead",
                    attempts=int(row["attempts"]),
                    last_error="Webhook or event no longer exists",
                )
                counts["dead"] += 1
                return
            if event_filter is not None:
                event = await event_filter(event)
                if event is None:
                    store.mark_delivery(
                        row["id"],
                        status="dead",
                        attempts=int(row["attempts"]),
                        last_error="Privacy policy blocked delivery",
                    )
                    counts["dead"] += 1
                    return
            result = await deliver_webhook(
                url=str(subscription["webhook_url"]),
                secret=str(subscription.get("webhook_secret") or ""),
                delivery_id=str(row["id"]),
                subscription_id=str(subscription["id"]),
                event=event,
                attempts=int(row["attempts"]),
                timeout=timeout,
                allowed_hosts=allowed_hosts,
                allow_private=allow_private,
                resolver=resolver,
                transport=transport,
                now=moment,
            )
            if result.status == "delivered":
                store.mark_delivery(
                    row["id"],
                    status="delivered",
                    attempts=result.attempts,
                    last_error=None,
                    delivered_at=_now_iso(moment),
                )
                counts["delivered"] += 1
            elif result.status == "disabled":
                store.disable_webhook(
                    str(subscription["id"]),
                    result.error or "Webhook disabled by receiver",
                )
                store.mark_delivery(
                    row["id"],
                    status="dead",
                    attempts=result.attempts,
                    last_error=result.error,
                )
                counts["disabled"] += 1
            elif result.status == "retry":
                store.mark_delivery(
                    row["id"],
                    status="pending",
                    attempts=result.attempts,
                    next_attempt_at=result.next_attempt_at,
                    last_error=result.error,
                )
                counts["retry"] += 1
            else:
                store.mark_delivery(
                    row["id"],
                    status="dead",
                    attempts=result.attempts,
                    last_error=result.error,
                )
                counts["dead"] += 1

    await asyncio.gather(*(deliver(row) for row in due))
    return counts
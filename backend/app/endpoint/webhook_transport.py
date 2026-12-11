"""Pinned-IP HTTPS transport primitives for the endpoint webhook worker.

This module performs one bounded POST. It deliberately does not implement
polling, retries, persistence, or global enablement; the outbox state machine
owns retry decisions. Redirects are never followed.
"""
from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import time
from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import UUID

from app.endpoint.webhooks import (
    WebhookConfigurationError,
    resolve_webhook_addresses,
    sign_webhook_payload,
    validate_webhook_url,
)

_MAX_REQUEST_BYTES = 1_048_576
_MAX_RESPONSE_BYTES = 65_536
_CONNECT_TIMEOUT_SECONDS = 3.0
_READ_TIMEOUT_SECONDS = 5.0
_TOTAL_TIMEOUT_SECONDS = 10.0
_MAX_ERROR_CODE = 64


class WebhookTransportError(RuntimeError):
    """A bounded, non-secret transport failure."""


@dataclass(frozen=True)
class WebhookDeliveryResult:
    outcome: str
    http_status: int | None
    error_code: str | None
    duration_ms: int


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that connects to a pinned IP but verifies DNS hostname."""

    def __init__(self, hostname: str, pinned_ip: str, *, timeout: float,
                 context: ssl.SSLContext) -> None:
        super().__init__(hostname, port=443, timeout=timeout, context=context)
        address = ipaddress.ip_address(pinned_ip)
        if not address.is_global:
            raise WebhookTransportError("unsafe_pinned_address")
        self._pinned_ip = address.compressed

    def connect(self) -> None:
        raw_socket = socket.create_connection(
            (self._pinned_ip, self.port), self.timeout, self.source_address
        )
        try:
            # self.host remains the original DNS name: SNI and certificate
            # hostname verification therefore use the destination hostname.
            self.sock = self._context.wrap_socket(raw_socket, server_hostname=self.host)
        except Exception:
            raw_socket.close()
            raise


def _error_code(exc: BaseException) -> str:
    """Map exceptions to short stable codes; never persist exception text."""
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(exc, ssl.SSLError):
        return "tls_error"
    if isinstance(exc, (OSError, http.client.HTTPException)):
        return "network_error"
    if isinstance(exc, WebhookConfigurationError):
        return "destination_rejected"
    return "transport_error"


def deliver_webhook_once(
    target_url: str,
    *,
    secret: bytes,
    body: bytes,
    event_id: str,
    timestamp: int,
    resolver=socket.getaddrinfo,
    connection_factory=None,
) -> WebhookDeliveryResult:
    """Send one signed HTTPS POST to a validated, DNS-pinned public address.

    DNS is resolved immediately before delivery. Every returned address must
    be globally routable. A single selected address is used for the TCP socket;
    TLS SNI and certificate validation retain the original hostname. No
    redirects are followed. Response content is read only to enforce a size
    ceiling and is never returned or persisted.
    """
    started = time.monotonic()
    if not isinstance(body, bytes) or len(body) > _MAX_REQUEST_BYTES:
        return WebhookDeliveryResult("dead_letter", None, "request_too_large", 0)
    try:
        UUID(event_id)
    except (ValueError, TypeError, AttributeError):
        return WebhookDeliveryResult("dead_letter", None, "invalid_event_id", 0)
    if not isinstance(timestamp, int) or isinstance(timestamp, bool) or timestamp <= 0:
        return WebhookDeliveryResult("dead_letter", None, "invalid_timestamp", 0)

    try:
        validate_webhook_url(target_url)
        parsed = urlsplit(target_url)
        hostname = parsed.hostname
        if not hostname:
            raise WebhookConfigurationError("missing hostname")
        addresses = resolve_webhook_addresses(target_url, resolver=resolver)
        # Stable selection prevents retry fan-out across all DNS answers.
        pinned_ip = addresses[0]
        signature = sign_webhook_payload(secret, timestamp, body)
        context = ssl.create_default_context()
        context.check_hostname = True
        context.verify_mode = ssl.CERT_REQUIRED
        factory = connection_factory or _PinnedHTTPSConnection
        connection = factory(
            hostname, pinned_ip, timeout=_CONNECT_TIMEOUT_SECONDS, context=context
        )
        connection.connect()
        if connection.sock is not None:
            connection.sock.settimeout(_READ_TIMEOUT_SECONDS)
        path = parsed.path or "/"
        connection.request("POST", path, body=body, headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Content-Length": str(len(body)),
            "User-Agent": "AEGIS-Webhook-Worker/1",
            "X-Aegis-Timestamp": str(timestamp),
            "X-Aegis-Signature": signature,
            "Idempotency-Key": str(UUID(event_id)),
            "Connection": "close",
        })
        response = connection.getresponse()
        # Never follow 3xx. Read at most one byte beyond the configured cap.
        response_body = response.read(_MAX_RESPONSE_BYTES + 1)
        if len(response_body) > _MAX_RESPONSE_BYTES:
            return WebhookDeliveryResult(
                "retry", response.status, "response_too_large",
                int((time.monotonic() - started) * 1000),
            )
        status = int(response.status)
        if 200 <= status < 300:
            outcome, code = "delivered", None
        elif status in (408, 425, 429) or 500 <= status <= 599:
            outcome, code = "retry", f"http_{status}"
        elif 300 <= status <= 399:
            outcome, code = "dead_letter", "redirect_rejected"
        else:
            outcome, code = "dead_letter", f"http_{status}"
        return WebhookDeliveryResult(
            outcome, status, code, int((time.monotonic() - started) * 1000)
        )
    except (WebhookConfigurationError, WebhookTransportError) as exc:
        code = str(exc) if str(exc) in {
            "destination_rejected", "unsafe_pinned_address"
        } else "destination_rejected"
        return WebhookDeliveryResult(
            "dead_letter", None, code, int((time.monotonic() - started) * 1000)
        )
    except (TimeoutError, socket.timeout, ssl.SSLError, OSError,
            http.client.HTTPException) as exc:
        return WebhookDeliveryResult(
            "retry", None, _error_code(exc), int((time.monotonic() - started) * 1000)
        )
    except Exception:
        return WebhookDeliveryResult(
            "retry", None, "transport_error", int((time.monotonic() - started) * 1000)
        )
    finally:
        if "connection" in locals():
            try:
                connection.close()
            except Exception:
                pass

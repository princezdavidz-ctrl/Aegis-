"""Tests for the pinned-IP webhook HTTPS transport."""
import socket

from app.endpoint.webhook_transport import (
    WebhookDeliveryResult,
    deliver_webhook_once,
)


def _record(address):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    sockaddr = (address, 443, 0, 0) if family == socket.AF_INET6 else (address, 443)
    return (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)


class FakeSocket:
    def __init__(self):
        self.timeout = None

    def settimeout(self, value):
        self.timeout = value


class FakeResponse:
    def __init__(self, status=204, body=b"ok"):
        self.status = status
        self._body = body

    def read(self, size):
        return self._body[:size]


class FakeConnection:
    def __init__(self, hostname, pinned_ip, *, timeout, context, status=204, response_body=b"ok"):
        self.hostname = hostname
        self.pinned_ip = pinned_ip
        self.timeout = timeout
        self.context = context
        self.sock = FakeSocket()
        self.status = status
        self.response_body = response_body
        self.request_args = None
        self.connected = False
        self.closed = False

    def connect(self):
        self.connected = True

    def request(self, method, path, *, body, headers):
        self.request_args = (method, path, body, headers)

    def getresponse(self):
        return FakeResponse(self.status, self.response_body)

    def close(self):
        self.closed = True


def _deliver(factory, *, status=204, response_body=b"ok", addresses=None):
    made = []

    def make(hostname, pinned_ip, **kwargs):
        conn = factory(hostname, pinned_ip, status=status,
                       response_body=response_body, **kwargs)
        made.append(conn)
        return conn

    result = deliver_webhook_once(
        "https://hooks.example.org/aegis",
        secret=b"s" * 32,
        body=b'{"event":"endpoint.health"}',
        event_id="3f0f6ec5-6ad7-4d44-95c6-cd893c9f18d5",
        timestamp=1_800_000_000,
        resolver=lambda *_args, **_kwargs: [
            _record(value) for value in (addresses or ["8.8.8.8", "1.1.1.1"])
        ],
        connection_factory=make,
    )
    return result, made


def test_success_posts_signed_payload_to_one_pinned_public_ip():
    result, connections = _deliver(FakeConnection)
    assert result.outcome == "delivered"
    assert result.http_status == 204
    assert len(connections) == 1
    conn = connections[0]
    assert conn.hostname == "hooks.example.org"
    assert conn.pinned_ip == "1.1.1.1"
    assert conn.connected and conn.closed
    method, path, body, headers = conn.request_args
    assert (method, path, body) == ("POST", "/aegis", b'{"event":"endpoint.health"}')
    assert headers["X-Aegis-Signature"].startswith("v1=")
    assert headers["Idempotency-Key"] == "3f0f6ec5-6ad7-4d44-95c6-cd893c9f18d5"
    assert conn.context.check_hostname is True


def test_redirect_is_never_followed_and_is_permanent_failure():
    result, connections = _deliver(FakeConnection, status=302)
    assert result == WebhookDeliveryResult("dead_letter", 302, "redirect_rejected", result.duration_ms)
    assert len(connections) == 1
    assert connections[0].request_args[0] == "POST"


def test_retryable_and_permanent_http_statuses_are_classified():
    retry, _ = _deliver(FakeConnection, status=503)
    permanent, _ = _deliver(FakeConnection, status=400)
    assert (retry.outcome, retry.error_code) == ("retry", "http_503")
    assert (permanent.outcome, permanent.error_code) == ("dead_letter", "http_400")


def test_oversized_response_is_bounded_and_not_returned():
    result, _ = _deliver(FakeConnection, response_body=b"x" * 70_000)
    assert (result.outcome, result.error_code) == ("retry", "response_too_large")


def test_mixed_public_and_private_dns_answer_fails_closed_before_connect():
    result, connections = _deliver(FakeConnection, addresses=["8.8.8.8", "10.0.0.2"])
    assert (result.outcome, result.error_code) == ("dead_letter", "destination_rejected")
    assert connections == []


def test_invalid_event_id_and_oversized_request_are_rejected_without_network():
    args = dict(
        target_url="https://hooks.example.org/aegis",
        secret=b"s" * 32,
        body=b"{}",
        timestamp=1_800_000_000,
        resolver=lambda *_args, **_kwargs: [_record("8.8.8.8")],
        connection_factory=FakeConnection,
    )
    invalid_id = deliver_webhook_once(event_id="not-a-uuid", **args)
    oversized = deliver_webhook_once(
        event_id="3f0f6ec5-6ad7-4d44-95c6-cd893c9f18d5",
        **{**args, "body": b"x" * 1_048_577},
    )
    assert (invalid_id.outcome, invalid_id.error_code) == ("dead_letter", "invalid_event_id")
    assert (oversized.outcome, oversized.error_code) == ("dead_letter", "request_too_large")

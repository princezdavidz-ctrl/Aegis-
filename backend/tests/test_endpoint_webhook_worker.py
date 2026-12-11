from __future__ import annotations

import pytest

from app.endpoint.webhook_worker import WebhookDeliveryWorker, _json_body


def test_json_body_is_stable_and_compact():
    assert _json_body({"z": 1, "a": "ok"}) == b'{"a":"ok","z":1}'


def test_json_body_rejects_non_json_numbers():
    with pytest.raises(ValueError):
        _json_body({"not_finite": float("nan")})


def test_json_body_rejects_oversized_payload():
    with pytest.raises(ValueError, match="payload_too_large"):
        _json_body({"value": "x" * 1_048_600})


def test_worker_rejects_unbounded_concurrency():
    with pytest.raises(ValueError, match="max_concurrency"):
        WebhookDeliveryWorker(None, None, max_concurrency=5)


def test_worker_rejects_zero_concurrency():
    with pytest.raises(ValueError, match="max_concurrency"):
        WebhookDeliveryWorker(None, None, max_concurrency=0)

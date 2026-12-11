"""Unit tests for the fail-closed webhook worker runtime."""
import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.workers import webhook_delivery as worker
from app.endpoint.webhook_transport import WebhookDeliveryResult


def _row(**overrides):
    values = {
        "outbox_id": uuid4(),
        "tenant_id": uuid4(),
        "destination_id": uuid4(),
        "target_url": "https://hooks.example.org/aegis",
        "event_type": "endpoint.health",
        "idempotency_key": "a-source-event-key",
        "payload": {"event": "endpoint.health", "status": "offline"},
        "attempt_number": 1,
        "lease_token": uuid4(),
        "lease_expires_at": None,
        "secret_ciphertext": b"ciphertext",
        "secret_key_ref": "arn:aws:kms:region:account:key/example",
        "secret_version": 1,
    }
    values.update(overrides)
    return values


def test_worker_config_requires_explicit_process_opt_in(monkeypatch):
    monkeypatch.delenv("AEGIS_WEBHOOK_WORKER_ENABLED", raising=False)
    monkeypatch.setenv("AEGIS_WEBHOOK_WORKER_DATABASE_URL", "postgresql+asyncpg://worker@db/aegis")
    with pytest.raises(RuntimeError, match="explicit opt-in"):
        worker.WorkerConfig.from_environment()


def test_worker_config_rejects_runtime_role_url_and_unsafe_limits(monkeypatch):
    monkeypatch.setenv("AEGIS_WEBHOOK_WORKER_ENABLED", "true")
    monkeypatch.setenv("AEGIS_WEBHOOK_WORKER_DATABASE_URL", "sqlite+aiosqlite:///test.db")
    with pytest.raises(RuntimeError, match="PostgreSQL asyncpg"):
        worker.WorkerConfig.from_environment()
    monkeypatch.setenv("AEGIS_WEBHOOK_WORKER_DATABASE_URL", "postgresql+asyncpg://worker@db/aegis")
    monkeypatch.setenv("AEGIS_WEBHOOK_WORKER_BATCH_SIZE", "51")
    with pytest.raises(RuntimeError, match="out of range"):
        worker.WorkerConfig.from_environment()


def test_payload_serialization_is_stable_and_bounded():
    assert worker._serialize_payload({"z": 1, "a": 2}) == b'{"a":2,"z":1}'
    with pytest.raises(ValueError):
        worker._serialize_payload(["not", "an", "object"])
    with pytest.raises(ValueError):
        worker._serialize_payload({"bad": float("nan")})


def test_finish_arguments_map_transport_outcomes_to_database_contract():
    row = _row()
    result = WebhookDeliveryResult("retry", 503, "http_503", 123)
    args = worker._finish_args(row, result)
    assert args == {
        "outbox_id": row["outbox_id"],
        "lease_token": row["lease_token"],
        "outcome": "retryable",
        "http_status": 503,
        "error_code": "http_503",
        "duration_ms": 123,
    }


def test_claimed_delivery_decrypts_with_tenant_destination_and_secret_version(monkeypatch):
    row = _row()
    observed = {}

    class FakeProvider:
        def __init__(self, kms, key_id):
            observed["key_id"] = key_id

        def decrypt(self, envelope, *, tenant_id, destination_id, secret_version):
            observed.update(tenant_id=tenant_id, destination_id=destination_id,
                            secret_version=secret_version, envelope=envelope)
            return b"s" * 32

    def fake_transport(url, **kwargs):
        observed["url"] = url
        observed["transport"] = kwargs
        return WebhookDeliveryResult("delivered", 204, None, 7)

    monkeypatch.setattr(worker, "KMSWebhookSecretProvider", FakeProvider)
    monkeypatch.setattr(worker, "deliver_webhook_once", fake_transport)
    result = worker._deliver_claimed(row, object())
    assert result.outcome == "delivered"
    assert observed["key_id"] == row["secret_key_ref"]
    assert observed["tenant_id"] == str(row["tenant_id"])
    assert observed["destination_id"] == str(row["destination_id"])
    assert observed["secret_version"] == 1
    assert observed["transport"]["event_id"] == str(row["outbox_id"])
    assert observed["transport"]["secret"] == b"s" * 32
    assert observed["transport"]["body"] == b'{"event":"endpoint.health","status":"offline"}'


def test_claimed_delivery_fails_closed_on_kms_error(monkeypatch):
    row = _row()

    class BrokenProvider:
        def __init__(self, *_args):
            pass

        def decrypt(self, *_args, **_kwargs):
            raise worker.WebhookSecretEncryptionError("do not expose this")

    monkeypatch.setattr(worker, "KMSWebhookSecretProvider", BrokenProvider)
    result = worker._deliver_claimed(row, object())
    assert (result.outcome, result.error_code) == ("retry", "worker_preparation_error")


class FakeResult:
    def __init__(self, *, rows=None, scalar=None):
        self._rows = rows or []
        self._scalar = scalar

    def mappings(self):
        return self

    def all(self):
        return self._rows

    def scalar_one(self):
        return self._scalar


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def execute(self, *_args, **_kwargs):
        return self.responses.pop(0)

    async def commit(self):
        self.committed = True


class FakeFactory:
    def __init__(self, responses):
        self.responses = list(responses)
        self.sessions = []

    def __call__(self):
        session = FakeSession([self.responses.pop(0)])
        self.sessions.append(session)
        return session


@pytest.mark.asyncio
async def test_claim_commits_lease_before_returning_rows():
    row = _row()
    factory = FakeFactory([FakeResult(rows=[row])])
    rows = await worker.claim_batch(factory, 10)
    assert rows == [row]
    assert factory.sessions[0].committed is True


@pytest.mark.asyncio
async def test_finish_persists_only_bounded_outcome_and_commits():
    row = _row()
    factory = FakeFactory([FakeResult(scalar="delivered")])
    result = WebhookDeliveryResult("delivered", 204, None, 12)
    state = await worker.finish_delivery(factory, row, result)
    assert state == "delivered"
    assert factory.sessions[0].committed is True


@pytest.mark.asyncio
async def test_process_batch_uses_transport_then_persists_finish(monkeypatch):
    row = _row()
    factory = FakeFactory([FakeResult(scalar="delivered")])
    observed = {}

    def fake_deliver(_row, _kms):
        observed["called"] = True
        return WebhookDeliveryResult("delivered", 204, None, 1)

    monkeypatch.setattr(worker, "_deliver_claimed", fake_deliver)
    states = await worker.process_batch(factory, object(), [row])
    assert states == ["delivered"]
    assert observed["called"] is True
    assert factory.sessions[0].committed is True


@pytest.mark.asyncio
async def test_empty_batch_does_not_touch_database():
    assert await worker.process_batch(None, None, []) == []

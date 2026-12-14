"""Tests for signed endpoint command envelopes and fail-closed verification."""
import base64
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import ValidationError

from app.endpoint.commands import (
    EndpointCommand,
    SignedEndpointCommand,
    canonical_command_bytes,
    sign_endpoint_command,
    verify_endpoint_command,
)


def make_command(**overrides):
    now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
    values = {
        "command_id": uuid4(),
        "approval_action_id": uuid4(),
        "tenant_id": uuid4(),
        "device_id": uuid4(),
        "action": "isolate",
        "issued_at": now,
        "expires_at": now + timedelta(minutes=2),
        "nonce": "a" * 48,
        "reason": "Approved containment after confirmed endpoint alert",
    }
    values.update(overrides)
    return EndpointCommand(**values)


def test_command_is_signed_and_verified_for_bound_tenant_and_device():
    private_key = Ed25519PrivateKey.generate()
    command = make_command()
    envelope = sign_endpoint_command(command, private_key)
    assert verify_endpoint_command(
        envelope,
        public_key=private_key.public_key(),
        expected_tenant_id=command.tenant_id,
        expected_device_id=command.device_id,
        now=command.issued_at + timedelta(seconds=1),
    )


def test_signature_tampering_fails_closed():
    private_key = Ed25519PrivateKey.generate()
    command = make_command()
    envelope = sign_endpoint_command(command, private_key)
    changed = command.model_copy(update={"action": "release"})
    tampered = SignedEndpointCommand(
        command=changed, signature_b64=envelope.signature_b64
    )
    assert not verify_endpoint_command(
        tampered,
        public_key=private_key.public_key(),
        expected_tenant_id=command.tenant_id,
        expected_device_id=command.device_id,
        now=command.issued_at,
    )


@pytest.mark.parametrize("identity", ["tenant_id", "device_id"])
def test_command_cannot_be_replayed_across_tenant_or_device(identity):
    private_key = Ed25519PrivateKey.generate()
    command = make_command()
    envelope = sign_endpoint_command(command, private_key)
    expected = {
        "expected_tenant_id": command.tenant_id,
        "expected_device_id": command.device_id,
    }
    expected[identity.replace("tenant_id", "expected_tenant_id").replace(
        "device_id", "expected_device_id"
    )] = uuid4()
    assert not verify_endpoint_command(
        envelope, public_key=private_key.public_key(), now=command.issued_at,
        **expected,
    )


def test_expired_command_is_rejected_even_with_valid_signature():
    private_key = Ed25519PrivateKey.generate()
    command = make_command()
    envelope = sign_endpoint_command(command, private_key)
    assert not verify_endpoint_command(
        envelope,
        public_key=private_key.public_key(),
        expected_tenant_id=command.tenant_id,
        expected_device_id=command.device_id,
        now=command.expires_at,
    )


def test_future_issued_command_beyond_clock_skew_is_rejected():
    private_key = Ed25519PrivateKey.generate()
    command = make_command()
    envelope = sign_endpoint_command(command, private_key)
    assert not verify_endpoint_command(
        envelope,
        public_key=private_key.public_key(),
        expected_tenant_id=command.tenant_id,
        expected_device_id=command.device_id,
        now=command.issued_at - timedelta(minutes=1),
    )


def test_command_ttl_is_bounded_and_timestamps_must_be_aware():
    now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
    with pytest.raises(ValidationError):
        make_command(expires_at=now + timedelta(minutes=6))
    with pytest.raises(ValidationError):
        make_command(issued_at=datetime(2026, 12, 14, 12, 0))


def test_only_allowlisted_actions_are_accepted():
    with pytest.raises(ValidationError):
        make_command(action="shell")


def test_signature_encoding_is_strict():
    command = make_command()
    with pytest.raises(ValidationError):
        SignedEndpointCommand(command=command, signature_b64="!" * 88)


def test_canonical_bytes_are_stable():
    command = make_command()
    assert canonical_command_bytes(command) == canonical_command_bytes(command)
    assert b'"action":"isolate"' in canonical_command_bytes(command)

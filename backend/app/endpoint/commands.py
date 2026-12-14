"""Signed, short-lived endpoint command protocol primitives.

These helpers define and verify command authenticity only. They do not persist,
dispatch, authorize, or execute commands. The caller must enforce approval state,
tenant/device ownership, replay storage, and release/recovery policy.
"""
from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import UUID

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

COMMAND_SCHEMA_VERSION = 1
MAX_COMMAND_TTL_SECONDS = 300
MAX_CLOCK_SKEW_SECONDS = 30
ED25519_SIGNATURE_BYTES = 64
ED25519_PUBLIC_KEY_BYTES = 32


class EndpointCommand(BaseModel):
    """Immutable command claims covered by the Ed25519 signature."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = COMMAND_SCHEMA_VERSION
    command_id: UUID
    approval_action_id: UUID
    tenant_id: UUID
    device_id: UUID
    action: Literal["isolate", "release"]
    issued_at: datetime
    expires_at: datetime
    nonce: str = Field(min_length=32, max_length=128)
    reason: str = Field(min_length=10, max_length=1000)

    @field_validator("issued_at", "expires_at")
    @classmethod
    def require_aware_timestamps(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("command timestamps must be timezone-aware")
        return value.astimezone(timezone.utc)

    @field_validator("nonce", "reason")
    @classmethod
    def reject_control_characters(cls, value: str) -> str:
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("command text must not contain control characters")
        return value

    @model_validator(mode="after")
    def validate_lifetime(self) -> "EndpointCommand":
        lifetime = (self.expires_at - self.issued_at).total_seconds()
        if lifetime <= 0 or lifetime > MAX_COMMAND_TTL_SECONDS:
            raise ValueError("command lifetime must be between 0 and 300 seconds")
        return self


class SignedEndpointCommand(BaseModel):
    """Wire envelope; signatures are strict standard Base64."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    command: EndpointCommand
    signature_b64: str = Field(min_length=88, max_length=88)

    @field_validator("signature_b64")
    @classmethod
    def validate_signature_encoding(cls, value: str) -> str:
        try:
            raw = base64.b64decode(value, validate=True)
        except (ValueError, TypeError):
            raise ValueError("signature must be valid Base64") from None
        if len(raw) != ED25519_SIGNATURE_BYTES:
            raise ValueError("signature must contain 64 bytes")
        return value


def canonical_command_bytes(command: EndpointCommand) -> bytes:
    """Return deterministic UTF-8 JSON bytes shared by server and agents."""
    return json.dumps(
        command.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


def sign_endpoint_command(
    command: EndpointCommand, private_key: Ed25519PrivateKey
) -> SignedEndpointCommand:
    """Sign a validated command; private-key custody remains with the caller."""
    signature = private_key.sign(canonical_command_bytes(command))
    return SignedEndpointCommand(
        command=command,
        signature_b64=base64.b64encode(signature).decode("ascii"),
    )


def verify_endpoint_command(
    envelope: SignedEndpointCommand,
    *,
    public_key: Ed25519PublicKey,
    expected_tenant_id: UUID,
    expected_device_id: UUID,
    now: datetime | None = None,
    clock_skew_seconds: int = MAX_CLOCK_SKEW_SECONDS,
) -> bool:
    """Fail closed on signature, identity, expiry, or issue-time violations.

    Replay prevention is deliberately external: agents must atomically persist
    accepted command IDs/nonces before applying an action.
    """
    try:
        if not 0 <= clock_skew_seconds <= 120:
            return False
        command = envelope.command
        if command.tenant_id != expected_tenant_id:
            return False
        if command.device_id != expected_device_id:
            return False
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None or current.utcoffset() is None:
            return False
        current = current.astimezone(timezone.utc)
        if command.issued_at > current + timedelta(seconds=clock_skew_seconds):
            return False
        if command.expires_at <= current:
            return False
        if command.expires_at - command.issued_at > timedelta(
            seconds=MAX_COMMAND_TTL_SECONDS
        ):
            return False
        signature = base64.b64decode(envelope.signature_b64, validate=True)
        public_key.verify(signature, canonical_command_bytes(command))
        return True
    except (InvalidSignature, ValueError, TypeError, OverflowError):
        return False

"""Authenticated endpoint enrollment, signed ingestion and revocation APIs."""
from __future__ import annotations

import base64
import hashlib
from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.endpoint.identity import create_enrollment_token, verify_endpoint_event_signature
from app.endpoint.schemas import EndpointPlatform, EndpointTelemetryEnvelope
from app.repositories.endpoint_response import (
    approve_endpoint_isolation, list_endpoint_response_actions, request_endpoint_isolation,
)
from app.repositories.endpoint_detections import (
    list_endpoint_detections, update_endpoint_detection_status,
)
from app.repositories.endpoint_devices import (
    accept_event, create_invitation, get_active_device_key, list_devices, redeem_invitation, revoke_device,
)
from app.security.authentication import get_current_principal
from app.security.identity import Principal
from app.security.tenant import TenantContext, get_tenant_context

router = APIRouter(prefix="/api/v1/endpoints", tags=["endpoint-security"])


class InvitationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    platform: EndpointPlatform
    ttl_minutes: int = Field(default=60, ge=5, le=1440)


class InvitationOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    invitation_id: UUID
    platform: EndpointPlatform
    expires_at: datetime
    enrollment_token: str


class EnrollmentInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    enrollment_token: str = Field(min_length=32, max_length=256)
    platform: EndpointPlatform
    public_key_b64: str = Field(min_length=40, max_length=64)
    hostname: str = Field(min_length=1, max_length=255)
    agent_version: str = Field(min_length=1, max_length=64)

    @field_validator("hostname", "agent_version")
    @classmethod
    def normalize_metadata(cls, value: str) -> str:
        value = value.strip()
        if not value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ValueError("metadata must be non-empty and contain no control characters")
        return value


class EnrollmentOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    device_id: UUID
    platform: EndpointPlatform
    hostname: str
    agent_version: str
    enrolled_at: datetime


class EndpointDeviceSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    device_id: UUID
    platform: EndpointPlatform
    hostname: str
    agent_version: str
    status: str
    enrolled_at: datetime
    last_seen_at: datetime | None
    last_heartbeat_at: datetime | None
    health_status: str
    last_sequence: int
    revoked_at: datetime | None
    last_event_type: str | None
    last_event_received_at: datetime | None


class EndpointFleetOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    items: list[EndpointDeviceSummary]
    limit: int


class SignedEventInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    event: EndpointTelemetryEnvelope
    signature_b64: str = Field(min_length=80, max_length=100)


class EventAcceptedOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    device_id: UUID
    event_id: UUID
    sequence: int
    received_at: datetime


class EndpointDetectionSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    detection_id: UUID
    device_id: UUID
    source_event_id: UUID
    rule_id: str
    severity: Literal["low", "medium", "high", "critical"]
    title: str
    description: str
    evidence: dict[str, object]
    status: Literal["open", "acknowledged", "resolved"]
    detected_at: datetime
    updated_at: datetime


class EndpointDetectionListOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    items: list[EndpointDetectionSummary]
    limit: int
    status: Literal["all", "open", "acknowledged", "resolved"]


class EndpointDetectionStatusInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    status: Literal["acknowledged", "resolved"]


class EndpointDetectionStatusOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    detection_id: UUID
    status: Literal["acknowledged", "resolved"]


class EndpointIsolationRequestInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    reason: str = Field(min_length=10, max_length=1000)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 10 or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ValueError("a clear reason is required")
        return value


class EndpointResponseActionSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    action_id: UUID
    device_id: UUID
    action: Literal["isolate"]
    reason: str
    status: Literal["pending_approval", "approved_for_dispatch", "rejected", "expired"]
    requested_by: str
    requested_at: datetime
    expires_at: datetime
    approved_by: str | None
    approved_at: datetime | None


class EndpointResponseActionListOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    items: list[EndpointResponseActionSummary]
    limit: int


class EndpointResponseActionOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    action_id: UUID
    status: Literal["pending_approval", "approved_for_dispatch"]
    expires_at: datetime | None = None
    approved_at: datetime | None = None


def _provisioner_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    factory = getattr(request.app.state, "provisioner_session_factory", None)
    if factory is None:
        raise HTTPException(status_code=503, detail="endpoint_service_unavailable")
    return factory


def _endpoint_health(
    last_heartbeat_at: datetime | None,
    status: str,
    now: datetime | None = None,
    *,
    online_threshold_seconds: int = 120,
    stale_threshold_seconds: int = 900,
) -> str:
    if status == "revoked":
        return "revoked"
    if last_heartbeat_at is None:
        return "never_reported"
    current = now or datetime.now(timezone.utc)
    age_seconds = max(0.0, (current - last_heartbeat_at).total_seconds())
    if age_seconds <= online_threshold_seconds:
        return "online"
    if age_seconds <= stale_threshold_seconds:
        return "stale"
    return "offline"


def _require_endpoint_manager(tenant: TenantContext) -> None:
    if tenant.role not in {"tenant_admin", "security_manager"}:
        raise HTTPException(status_code=403, detail="endpoint_manager_required")


def _database_error(exc: DBAPIError) -> HTTPException:
    state = getattr(exc.orig, "sqlstate", None)
    if state == "42501":
        return HTTPException(status_code=403, detail="endpoint_manager_required")
    if state == "P0002":
        return HTTPException(status_code=404, detail="endpoint_not_found_or_invalid_invitation")
    if state == "23505":
        return HTTPException(status_code=409, detail="endpoint_event_replay_or_conflict")
    if state == "22023":
        return HTTPException(status_code=422, detail="invalid_endpoint_request")
    return HTTPException(status_code=503, detail="endpoint_service_unavailable")


@router.get("/devices", response_model=EndpointFleetOutput)
async def endpoint_fleet(request: Request, limit: int = Query(default=100, ge=1, le=500),
    tenant: TenantContext = Depends(get_tenant_context),
    principal: Principal = Depends(get_current_principal)) -> EndpointFleetOutput:
    _require_endpoint_manager(tenant)
    try:
        rows = await list_devices(_provisioner_factory(request), tenant_id=tenant.tenant_id,
            actor=principal.subject, limit=limit)
    except DBAPIError as exc:
        raise _database_error(exc) from None
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="endpoint_service_unavailable") from None
    settings = request.app.state.settings
    return EndpointFleetOutput(items=[
        EndpointDeviceSummary(**row, health_status=_endpoint_health(
            row.get("last_heartbeat_at"), row["status"],
            online_threshold_seconds=settings.endpoint_online_threshold_seconds,
            stale_threshold_seconds=settings.endpoint_stale_threshold_seconds,
        ))
        for row in rows
    ], limit=limit)


@router.post("/invitations", response_model=InvitationOutput, status_code=status.HTTP_201_CREATED)
async def issue_invitation(payload: InvitationInput, request: Request,
    tenant: TenantContext = Depends(get_tenant_context),
    principal: Principal = Depends(get_current_principal)) -> InvitationOutput:
    _require_endpoint_manager(tenant)
    token, digest = create_enrollment_token()
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=payload.ttl_minutes)
    try:
        result = await create_invitation(_provisioner_factory(request), tenant_id=tenant.tenant_id,
            actor=principal.subject, actor_type=principal.principal_type.value,
            request_id=uuid4(), digest=digest, platform=payload.platform.value, expires_at=expires_at)
    except DBAPIError as exc:
        raise _database_error(exc) from None
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="endpoint_service_unavailable") from None
    return InvitationOutput(invitation_id=result["id"], platform=result["platform"],
        expires_at=result["expires_at"], enrollment_token=token)


@router.post("/enroll", response_model=EnrollmentOutput, status_code=status.HTTP_201_CREATED)
async def enroll_device(payload: EnrollmentInput, request: Request) -> EnrollmentOutput:
    try:
        public_key = base64.b64decode(payload.public_key_b64, validate=True)
        if len(public_key) != 32:
            raise ValueError("invalid Ed25519 public key")
        fingerprint = hashlib.sha256(public_key).hexdigest()
        result = await redeem_invitation(_provisioner_factory(request),
            digest=hashlib.sha256(payload.enrollment_token.encode("utf-8")).hexdigest(),
            platform=payload.platform.value, public_key_b64=payload.public_key_b64,
            fingerprint=fingerprint, hostname=payload.hostname, agent_version=payload.agent_version)
    except (ValueError, TypeError):
        raise HTTPException(status_code=422, detail="invalid_endpoint_enrollment") from None
    except DBAPIError as exc:
        raise _database_error(exc) from None
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="endpoint_service_unavailable") from None
    return EnrollmentOutput(device_id=result["id"], platform=result["platform"],
        hostname=result["hostname"], agent_version=result["agent_version"],
        enrolled_at=datetime.now(timezone.utc))


@router.post("/events", response_model=EventAcceptedOutput, status_code=status.HTTP_202_ACCEPTED)
async def ingest_signed_event(payload: SignedEventInput, request: Request) -> EventAcceptedOutput:
    factory = _provisioner_factory(request)
    event = payload.event
    try:
        identity = await get_active_device_key(factory, device_id=event.device_id)
        if identity is None or not verify_endpoint_event_signature(event,
            public_key_b64=identity["public_key_b64"], signature_b64=payload.signature_b64):
            raise HTTPException(status_code=401, detail="invalid_endpoint_credential")
        settings = request.app.state.settings
        result = await accept_event(factory, device_id=event.device_id, sequence=event.sequence,
            event_id=event.event_id, event_type=event.event_type.value,
            observed_at=event.observed_at, payload=event.payload,
            online_threshold_seconds=settings.endpoint_online_threshold_seconds,
            stale_threshold_seconds=settings.endpoint_stale_threshold_seconds)
    except HTTPException:
        raise
    except DBAPIError as exc:
        raise _database_error(exc) from None
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="endpoint_service_unavailable") from None
    return EventAcceptedOutput(device_id=result["device_id"], event_id=result["event_id"],
        sequence=result["sequence"], received_at=result["received_at"])


@router.get("/detections", response_model=EndpointDetectionListOutput)
async def list_detections(
    request: Request,
    limit: int = Query(default=100, ge=1, le=200),
    detection_status: Literal["all", "open", "acknowledged", "resolved"] = Query(default="open", alias="status"),
    tenant: TenantContext = Depends(get_tenant_context),
    principal: Principal = Depends(get_current_principal),
) -> EndpointDetectionListOutput:
    _require_endpoint_manager(tenant)
    try:
        rows = await list_endpoint_detections(
            _provisioner_factory(request), tenant_id=tenant.tenant_id,
            actor=principal.subject, limit=limit, status=detection_status,
        )
    except DBAPIError as exc:
        raise _database_error(exc) from None
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="endpoint_service_unavailable") from None
    return EndpointDetectionListOutput(
        items=[EndpointDetectionSummary(**row) for row in rows],
        limit=limit, status=detection_status,
    )


@router.patch("/detections/{detection_id}/status", response_model=EndpointDetectionStatusOutput)
async def change_detection_status(
    detection_id: UUID,
    payload: EndpointDetectionStatusInput,
    request: Request,
    tenant: TenantContext = Depends(get_tenant_context),
    principal: Principal = Depends(get_current_principal),
) -> EndpointDetectionStatusOutput:
    _require_endpoint_manager(tenant)
    try:
        updated = await update_endpoint_detection_status(
            _provisioner_factory(request), tenant_id=tenant.tenant_id,
            detection_id=detection_id, actor=principal.subject, status=payload.status,
        )
    except DBAPIError as exc:
        raise _database_error(exc) from None
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="endpoint_service_unavailable") from None
    if not updated:
        raise HTTPException(status_code=404, detail="endpoint_detection_not_found_or_final")
    return EndpointDetectionStatusOutput(detection_id=detection_id, status=payload.status)


@router.post(
    "/devices/{device_id}/response/isolation",
    response_model=EndpointResponseActionOutput,
    status_code=status.HTTP_201_CREATED,
)
async def request_endpoint_isolation_route(
    device_id: UUID,
    payload: EndpointIsolationRequestInput,
    request: Request,
    tenant: TenantContext = Depends(get_tenant_context),
    principal: Principal = Depends(get_current_principal),
) -> EndpointResponseActionOutput:
    _require_endpoint_manager(tenant)
    try:
        result = await request_endpoint_isolation(
            _provisioner_factory(request), tenant_id=tenant.tenant_id,
            device_id=device_id, actor=principal.subject, reason=payload.reason,
        )
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == "23505":
            raise HTTPException(status_code=409, detail="endpoint_response_action_conflict") from None
        raise _database_error(exc) from None
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="endpoint_service_unavailable") from None
    return EndpointResponseActionOutput(
        action_id=result["action_id"], status=result["status"],
        expires_at=result["expires_at"],
    )


@router.post(
    "/response-actions/{action_id}/approve",
    response_model=EndpointResponseActionOutput,
)
async def approve_endpoint_isolation_route(
    action_id: UUID,
    request: Request,
    tenant: TenantContext = Depends(get_tenant_context),
    principal: Principal = Depends(get_current_principal),
) -> EndpointResponseActionOutput:
    _require_endpoint_manager(tenant)
    try:
        result = await approve_endpoint_isolation(
            _provisioner_factory(request), tenant_id=tenant.tenant_id,
            action_id=action_id, actor=principal.subject,
        )
    except DBAPIError as exc:
        raise _database_error(exc) from None
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="endpoint_service_unavailable") from None
    return EndpointResponseActionOutput(
        action_id=result["action_id"], status=result["status"],
        approved_at=result["approved_at"],
    )


@router.get("/response-actions", response_model=EndpointResponseActionListOutput)
async def list_endpoint_response_actions_route(
    request: Request,
    limit: int = Query(default=100, ge=1, le=200),
    tenant: TenantContext = Depends(get_tenant_context),
    principal: Principal = Depends(get_current_principal),
) -> EndpointResponseActionListOutput:
    _require_endpoint_manager(tenant)
    try:
        rows = await list_endpoint_response_actions(
            _provisioner_factory(request), tenant_id=tenant.tenant_id,
            actor=principal.subject, limit=limit,
        )
    except DBAPIError as exc:
        raise _database_error(exc) from None
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="endpoint_service_unavailable") from None
    return EndpointResponseActionListOutput(
        items=[EndpointResponseActionSummary(**row) for row in rows], limit=limit,
    )


@router.post("/{device_id}/revoke", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_endpoint(device_id: UUID, request: Request,
    tenant: TenantContext = Depends(get_tenant_context),
    principal: Principal = Depends(get_current_principal)) -> None:
    _require_endpoint_manager(tenant)
    try:
        await revoke_device(_provisioner_factory(request), tenant_id=tenant.tenant_id,
            device_id=device_id, actor=principal.subject,
            actor_type=principal.principal_type.value, request_id=uuid4())
    except DBAPIError as exc:
        raise _database_error(exc) from None
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="endpoint_service_unavailable") from None

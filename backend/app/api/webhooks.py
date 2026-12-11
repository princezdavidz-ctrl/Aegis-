"""Tenant-manager API for encrypted endpoint webhook destinations.

The signing secret is generated server-side and returned exactly once at
creation. Delivery remains disabled until a separately reviewed worker ships.
"""
from __future__ import annotations

import asyncio
import base64
import secrets
from datetime import datetime
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.endpoint.webhooks import WebhookConfigurationError, validate_webhook_url
from app.repositories.webhook_destinations import (
    create_webhook_destination, disable_webhook_destination, list_webhook_destinations,
)
from app.security.authentication import get_current_principal
from app.security.identity import Principal
from app.security.tenant import TenantContext, get_tenant_context

router = APIRouter(prefix="/api/v1/webhooks", tags=["webhook-management"])


class WebhookDestinationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    name: str = Field(min_length=1, max_length=120)
    target_url: str = Field(min_length=9, max_length=2048)
    event_types: list[str] = Field(min_length=1, max_length=32)

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        value = value.strip()
        if not value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ValueError("invalid destination name")
        return value

    @field_validator("target_url")
    @classmethod
    def validate_target(cls, value: str) -> str:
        try:
            return validate_webhook_url(value)
        except (WebhookConfigurationError, UnicodeError):
            raise ValueError("invalid webhook destination URL") from None

    @field_validator("event_types")
    @classmethod
    def validate_events(cls, values: list[str]) -> list[str]:
        normalized = [value.strip() for value in values]
        if any(not value or len(value) > 64 or not value[0].islower()
               or any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789_.-" for ch in value)
               for value in normalized):
            raise ValueError("invalid webhook event type")
        if len(set(normalized)) != len(normalized):
            raise ValueError("duplicate webhook event types are not allowed")
        return normalized


class WebhookDestinationView(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: UUID
    name: str
    target_url: str
    status: str
    event_types: list[str]
    secret_version: int
    created_at: datetime
    updated_at: datetime | None = None
    disabled_at: datetime | None = None


class WebhookDestinationList(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    items: list[WebhookDestinationView]


class WebhookDestinationCreated(WebhookDestinationView):
    signing_secret: str


def _manager(tenant: TenantContext) -> None:
    if tenant.role not in {"tenant_admin", "security_manager"}:
        raise HTTPException(status_code=403, detail="webhook_manager_required")


def _factory(request: Request) -> async_sessionmaker[AsyncSession]:
    factory = getattr(request.app.state, "provisioner_session_factory", None)
    if factory is None:
        raise HTTPException(status_code=503, detail="webhook_service_unavailable")
    return factory


def _provider(request: Request):
    provider = getattr(request.app.state, "webhook_secret_provider", None)
    if provider is None:
        raise HTTPException(status_code=503, detail="webhook_secret_service_unconfigured")
    return provider


def _database_error(exc: DBAPIError) -> HTTPException:
    state = getattr(exc.orig, "sqlstate", None)
    if state == "42501":
        return HTTPException(status_code=403, detail="webhook_manager_required")
    if state == "23505":
        return HTTPException(status_code=409, detail="webhook_destination_conflict")
    if state == "22023":
        return HTTPException(status_code=422, detail="invalid_webhook_destination")
    if state == "P0002":
        return HTTPException(status_code=404, detail="webhook_destination_not_found")
    return HTTPException(status_code=503, detail="webhook_service_unavailable")


@router.post("", response_model=WebhookDestinationCreated,
             status_code=status.HTTP_201_CREATED)
async def create_destination(
    payload: WebhookDestinationInput,
    request: Request,
    tenant: TenantContext = Depends(get_tenant_context),
    principal: Principal = Depends(get_current_principal),
) -> WebhookDestinationCreated:
    _manager(tenant)
    provider = _provider(request)
    destination_id = uuid4()
    signing_secret = secrets.token_bytes(32)
    try:
        ciphertext = await asyncio.to_thread(
            provider.encrypt, signing_secret,
            tenant_id=str(tenant.tenant_id),
            destination_id=str(destination_id),
            secret_version=1,
        )
        row = await create_webhook_destination(
            _factory(request), destination_id=destination_id,
            tenant_id=tenant.tenant_id, actor=principal.subject,
            name=payload.name, target_url=payload.target_url,
            event_types=payload.event_types, secret_ciphertext=ciphertext,
            secret_key_ref=provider.key_id,
        )
    except DBAPIError as exc:
        raise _database_error(exc) from None
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="webhook_service_unavailable") from None
    except Exception:
        # Do not expose KMS/provider errors or secret material to callers.
        raise HTTPException(status_code=503, detail="webhook_secret_service_unavailable") from None
    return WebhookDestinationCreated(
        **row, signing_secret=base64.b64encode(signing_secret).decode("ascii")
    )


@router.get("", response_model=WebhookDestinationList)
async def get_destinations(
    request: Request,
    tenant: TenantContext = Depends(get_tenant_context),
    principal: Principal = Depends(get_current_principal),
) -> WebhookDestinationList:
    _manager(tenant)
    try:
        rows = await list_webhook_destinations(
            _factory(request), tenant_id=tenant.tenant_id, actor=principal.subject
        )
    except DBAPIError as exc:
        raise _database_error(exc) from None
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="webhook_service_unavailable") from None
    return WebhookDestinationList(items=rows)


@router.delete("/{destination_id}", status_code=status.HTTP_204_NO_CONTENT)
async def disable_destination(
    destination_id: UUID,
    request: Request,
    tenant: TenantContext = Depends(get_tenant_context),
    principal: Principal = Depends(get_current_principal),
) -> None:
    _manager(tenant)
    try:
        changed = await disable_webhook_destination(
            _factory(request), tenant_id=tenant.tenant_id,
            destination_id=destination_id, actor=principal.subject,
        )
        if not changed:
            raise HTTPException(status_code=409, detail="webhook_destination_already_disabled")
    except HTTPException:
        raise
    except DBAPIError as exc:
        raise _database_error(exc) from None
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="webhook_service_unavailable") from None

"""PostgreSQL integration tests for endpoint process detections."""
from __future__ import annotations

import base64
import hashlib
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.endpoint.detection_worker import evaluate_endpoint_detection_batch
from app.repositories.endpoint_devices import accept_event

ADMIN_URL = os.getenv("AEGIS_TEST_ADMIN_DATABASE_URL")
PROVISIONER_URL = os.getenv("AEGIS_TEST_PROVISIONER_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not ADMIN_URL or not PROVISIONER_URL,
    reason="PostgreSQL endpoint integration URLs are not configured",
)


@pytest.mark.asyncio
async def test_process_event_creates_one_tenant_scoped_detection_and_audits_review():
    admin_engine = create_async_engine(ADMIN_URL)
    provisioner_engine = create_async_engine(PROVISIONER_URL)
    admin_factory = async_sessionmaker(admin_engine, expire_on_commit=False)
    provisioner_factory = async_sessionmaker(provisioner_engine, expire_on_commit=False)
    request_id = uuid4()
    actor = "oidc|endpoint-detection-owner"
    slug = f"endpoint-detection-{request_id.hex[:10]}"
    token = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    public_b64 = base64.b64encode(public).decode("ascii")
    fingerprint = hashlib.sha256(public).hexdigest()
    try:
        async with provisioner_factory() as session:
            tenant_id = (await session.execute(text("""
                SELECT tenant_id FROM public.aegis_provision_tenant(
                    :slug,'Endpoint Detection',:actor,:actor,'user',:request_id)
            """), {"slug":slug,"actor":actor,"request_id":request_id})).scalar_one()
            await session.commit()

        async with provisioner_factory() as session:
            await session.execute(text("""
                SELECT invitation_id FROM public.aegis_endpoint_create_invitation(
                    :tenant_id,:actor,'user',:request_id,:digest,'linux',:expires_at)
            """), {"tenant_id":tenant_id,"actor":actor,"request_id":uuid4(),
                "digest":digest,"expires_at":datetime.now(timezone.utc)+timedelta(minutes=30)})
            await session.commit()

        async with provisioner_factory() as session:
            device_id = (await session.execute(text("""
                SELECT device_id FROM public.aegis_endpoint_redeem_invitation(
                    :digest,'linux',:public_key_b64,:fingerprint,'detection-sensor','0.1.0')
            """), {"digest":digest,"public_key_b64":public_b64,
                "fingerprint":fingerprint})).scalar_one()
            await session.commit()

        source_event_id = uuid4()
        await accept_event(
            provisioner_factory,device_id=device_id,sequence=1,
            event_id=source_event_id,event_type="process",
            observed_at=datetime.now(timezone.utc),
            payload={"processes":[
                {"pid":4242,"name":"mimikatz"},
                {"pid":1,"name":"systemd"},
            ]},
        )
        first = await evaluate_endpoint_detection_batch(provisioner_factory,batch_size=10)
        assert (first.processed,first.detections_created) == (1,1)
        repeated = await evaluate_endpoint_detection_batch(provisioner_factory,batch_size=10)
        assert (repeated.processed,repeated.detections_created) == (0,0)

        async with admin_factory() as session:
            row = (await session.execute(text("""
                SELECT id,tenant_id,device_id,source_event_id,rule_id,severity,status,evidence
                FROM public.endpoint_detections
                WHERE tenant_id=:tenant_id AND source_event_id=:source_event_id
            """), {"tenant_id":tenant_id,"source_event_id":source_event_id})).one()
            assert row.tenant_id == tenant_id
            assert row.device_id == device_id
            assert row.rule_id == "endpoint.credential_access_tool_observed"
            assert row.severity == "medium"
            assert row.status == "open"
            assert row.evidence["matched_processes"] == [
                {"name":"mimikatz","pids":[4242]}
            ]
            detection_id = row.id
            await session.commit()

        async with provisioner_factory() as session:
            updated = (await session.execute(text("""
                SELECT public.aegis_endpoint_detection_update_status(
                    :tenant_id,:detection_id,:actor,'acknowledged')
            """), {"tenant_id":tenant_id,"detection_id":detection_id,"actor":actor})).scalar_one()
            assert updated is True
            await session.commit()

        async with admin_factory() as session:
            state = (await session.execute(text("""
                SELECT status FROM public.endpoint_detections WHERE id=:detection_id
            """), {"detection_id":detection_id})).scalar_one()
            audit = (await session.execute(text("""
                SELECT action,resource_type,resource_id FROM public.audit_events
                WHERE tenant_id=:tenant_id AND resource_type='endpoint_detection'
                  AND resource_id=:resource_id
            """), {"tenant_id":tenant_id,"resource_id":str(detection_id)})).one()
            assert state == "acknowledged"
            assert audit.action == "endpoint.detection.acknowledge"
            assert audit.resource_type == "endpoint_detection"
            await session.commit()
    finally:
        await provisioner_engine.dispose()
        await admin_engine.dispose()

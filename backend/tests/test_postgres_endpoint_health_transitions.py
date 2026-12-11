"""Integration coverage for durable, serialized endpoint health transitions."""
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

from app.endpoint.health_worker import evaluate_endpoint_health_batch, EndpointHealthTransitionConfig
from app.repositories.endpoint_devices import accept_event

ADMIN_URL = os.getenv("AEGIS_TEST_ADMIN_DATABASE_URL")
PROVISIONER_URL = os.getenv("AEGIS_TEST_PROVISIONER_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not ADMIN_URL or not PROVISIONER_URL,
    reason="PostgreSQL endpoint integration URLs are not configured",
)


@pytest.mark.asyncio
async def test_stale_offline_transitions_are_once_only_and_recovery_resets_state():
    admin_engine = create_async_engine(ADMIN_URL)
    provisioner_engine = create_async_engine(PROVISIONER_URL)
    admin_factory = async_sessionmaker(admin_engine, expire_on_commit=False)
    provisioner_factory = async_sessionmaker(provisioner_engine, expire_on_commit=False)
    request_id = uuid4()
    actor = "oidc|endpoint-health-worker-test"
    slug = f"endpoint-health-worker-{request_id.hex[:10]}"
    token = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    public_b64 = base64.b64encode(public).decode("ascii")
    fingerprint = hashlib.sha256(public).hexdigest()
    device_id = None
    try:
        async with provisioner_factory() as session:
            tenant_id = (await session.execute(text("""
                SELECT tenant_id FROM public.aegis_provision_tenant(
                    :slug,'Endpoint Health Worker',:actor,:actor,'user',:request_id)
            """), {"slug":slug,"actor":actor,"request_id":request_id})).scalar_one()
            await session.commit()

        async with provisioner_factory() as session:
            await session.execute(text("""
                SELECT * FROM public.aegis_webhook_create_destination(
                    CAST(:destination_id AS uuid),CAST(:tenant_id AS uuid),
                    CAST(:actor AS text),'health-events','https://health.example.org/hook',
                    ARRAY['endpoint.health.stale','endpoint.health.offline']::text[],
                    CAST(:ciphertext AS bytea),'test-kms-key',1::smallint,1::integer)
            """), {
                "destination_id":uuid4(),"tenant_id":tenant_id,"actor":actor,
                "ciphertext":b"x"*64,
            })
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
                    :digest,'linux',:public_key_b64,:fingerprint,'health-sensor','0.1.0')
            """), {"digest":digest,"public_key_b64":public_b64,
                "fingerprint":fingerprint})).scalar_one()
            await session.commit()

        first_heartbeat = uuid4()
        await accept_event(
            provisioner_factory,device_id=device_id,sequence=1,event_id=first_heartbeat,
            event_type="heartbeat",observed_at=datetime.now(timezone.utc),
            payload={"status":"healthy"},
        )
        async with admin_factory() as session:
            await session.execute(text("""
                UPDATE public.endpoint_devices
                SET last_heartbeat_at=now()-interval '20 seconds'
                WHERE id=:device_id
            """), {"device_id":device_id})
            await session.commit()

        config = EndpointHealthTransitionConfig(
            batch_size=10,online_threshold_seconds=10,stale_threshold_seconds=300
        )
        stale = await evaluate_endpoint_health_batch(provisioner_factory,config)
        assert (stale.evaluated,stale.enqueued) == (1,1)
        repeated = await evaluate_endpoint_health_batch(provisioner_factory,config)
        assert (repeated.evaluated,repeated.enqueued) == (0,0)

        async with admin_factory() as session:
            state = (await session.execute(text("""
                SELECT health_status FROM public.endpoint_health_state
                WHERE device_id=:device_id
            """), {"device_id":device_id})).scalar_one()
            assert state == "stale"
            await session.execute(text("""
                UPDATE public.endpoint_devices
                SET last_heartbeat_at=now()-interval '1 hour'
                WHERE id=:device_id
            """), {"device_id":device_id})
            await session.commit()

        offline = await evaluate_endpoint_health_batch(provisioner_factory,config)
        assert (offline.evaluated,offline.enqueued) == (1,1)
        repeated_offline = await evaluate_endpoint_health_batch(provisioner_factory,config)
        assert (repeated_offline.evaluated,repeated_offline.enqueued) == (0,0)

        async with admin_factory() as session:
            statuses = (await session.execute(text("""
                SELECT event_type FROM public.endpoint_webhook_outbox
                WHERE tenant_id=:tenant_id ORDER BY created_at,id
            """), {"tenant_id":tenant_id})).scalars().all()
            assert statuses == ["endpoint.health.stale","endpoint.health.offline"]
            current_state = (await session.execute(text("""
                SELECT health_status FROM public.endpoint_health_state
                WHERE device_id=:device_id
            """), {"device_id":device_id})).scalar_one()
            assert current_state == "offline"
            await session.commit()

        # A later accepted heartbeat and evaluator invocation serialize on the
        # device row; the heartbeat restores online and suppresses another alert.
        await accept_event(
            provisioner_factory,device_id=device_id,sequence=2,event_id=uuid4(),
            event_type="heartbeat",observed_at=datetime.now(timezone.utc),
            payload={"status":"healthy"},
        )
        recovered = await evaluate_endpoint_health_batch(provisioner_factory,config)
        assert (recovered.evaluated,recovered.enqueued) == (0,0)
        async with admin_factory() as session:
            current_state = (await session.execute(text("""
                SELECT health_status FROM public.endpoint_health_state
                WHERE device_id=:device_id
            """), {"device_id":device_id})).scalar_one()
            assert current_state == "online"
            await session.commit()
    finally:
        await provisioner_engine.dispose()
        await admin_engine.dispose()

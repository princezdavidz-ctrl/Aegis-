"""PostgreSQL integration tests for two-person endpoint response approvals."""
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

ADMIN_URL = os.getenv("AEGIS_TEST_ADMIN_DATABASE_URL")
PROVISIONER_URL = os.getenv("AEGIS_TEST_PROVISIONER_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not ADMIN_URL or not PROVISIONER_URL,
    reason="PostgreSQL endpoint integration URLs are not configured",
)


@pytest.mark.asyncio
async def test_endpoint_isolation_requires_distinct_manager_and_is_audited():
    admin_engine = create_async_engine(ADMIN_URL)
    provisioner_engine = create_async_engine(PROVISIONER_URL)
    admin_factory = async_sessionmaker(admin_engine, expire_on_commit=False)
    provisioner_factory = async_sessionmaker(provisioner_engine, expire_on_commit=False)
    request_id = uuid4()
    owner = "oidc|response-requester-" + request_id.hex[:12]
    approver = "oidc|response-approver-" + request_id.hex[:12]
    slug = f"endpoint-response-{request_id.hex[:10]}"
    token = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    try:
        async with provisioner_factory() as session:
            tenant_id = (await session.execute(text("""
                SELECT tenant_id FROM public.aegis_provision_tenant(
                    :slug,'Endpoint Response',:owner,:owner,'user',:request_id)
            """), {"slug":slug,"owner":owner,"request_id":request_id})).scalar_one()
            await session.commit()

        async with admin_factory() as session:
            await session.execute(text("""
                INSERT INTO public.tenant_memberships(id,tenant_id,subject,role,status,created_at)
                VALUES (:id,:tenant_id,:approver,'security_manager','active',clock_timestamp())
            """), {"id":uuid4(),"tenant_id":tenant_id,"approver":approver})
            await session.commit()

        async with provisioner_factory() as session:
            await session.execute(text("""
                SELECT invitation_id FROM public.aegis_endpoint_create_invitation(
                    :tenant_id,:owner,'user',:request_id,:digest,'linux',:expires_at)
            """), {"tenant_id":tenant_id,"owner":owner,"request_id":uuid4(),
                "digest":digest,"expires_at":datetime.now(timezone.utc)+timedelta(minutes=30)})
            await session.commit()

        async with provisioner_factory() as session:
            device_id = (await session.execute(text("""
                SELECT device_id FROM public.aegis_endpoint_redeem_invitation(
                    :digest,'linux',:public_key_b64,:fingerprint,'response-sensor','0.1.0')
            """), {"digest":digest,"public_key_b64":base64.b64encode(public).decode("ascii"),
                "fingerprint":hashlib.sha256(public).hexdigest()})).scalar_one()
            await session.commit()

        async with admin_factory() as session:
            privileges = (await session.execute(text("""
                SELECT
                  has_table_privilege('aegis_runtime','public.endpoint_response_actions','SELECT'),
                  has_table_privilege('aegis_provisioner','public.endpoint_response_actions','SELECT'),
                  has_function_privilege('aegis_runtime',
                    'public.aegis_endpoint_response_approve(uuid,uuid,text)','EXECUTE'),
                  has_function_privilege('aegis_provisioner',
                    'public.aegis_endpoint_response_approve(uuid,uuid,text)','EXECUTE')
            """))).one()
            assert privileges == (False,False,False,True)
            await session.commit()

        async with provisioner_factory() as session:
            request = (await session.execute(text("""
                SELECT action_id,status,expires_at
                FROM public.aegis_endpoint_response_request(
                  :tenant_id,:device_id,:actor,:reason)
            """), {"tenant_id":tenant_id,"device_id":device_id,"actor":owner,
                "reason":"Containment request for active credential exposure"})).one()
            await session.commit()
            assert request.status == "pending_approval"

        async with provisioner_factory() as session:
            with pytest.raises(Exception, match="active isolation request already exists"):
                await session.execute(text("""
                    SELECT * FROM public.aegis_endpoint_response_request(
                      :tenant_id,:device_id,:actor,:reason)
                """), {"tenant_id":tenant_id,"device_id":device_id,"actor":owner,
                    "reason":"Duplicate containment request for same endpoint"})
        
        # Expired pending requests are retired transactionally before a new request.
        async with admin_factory() as session:
            await session.execute(text("""
                UPDATE public.endpoint_response_actions
                SET expires_at=clock_timestamp()-interval '1 minute'
                WHERE id=:action_id
            """), {"action_id":request.action_id})
            await session.commit()

        async with provisioner_factory() as session:
            replacement_request = (await session.execute(text("""
                SELECT action_id,status,expires_at
                FROM public.aegis_endpoint_response_request(
                  :tenant_id,:device_id,:actor,:reason)
            """), {"tenant_id":tenant_id,"device_id":device_id,"actor":owner,
                "reason":"Renewed containment request after previous approval expired"})).one()
            await session.commit()
            assert replacement_request.status == "pending_approval"

        async with admin_factory() as session:
            expired_status = (await session.execute(text("""
                SELECT status FROM public.endpoint_response_actions WHERE id=:action_id
            """), {"action_id":request.action_id})).scalar_one()
            assert expired_status == "expired"
            await session.commit()

        async with provisioner_factory() as session:
            with pytest.raises(Exception, match="requester cannot approve"):
                await session.execute(text("""
                    SELECT * FROM public.aegis_endpoint_response_approve(
                      :tenant_id,:action_id,:actor)
                """), {"tenant_id":tenant_id,"action_id":replacement_request.action_id,"actor":owner})

        async with provisioner_factory() as session:
            approved = (await session.execute(text("""
                SELECT action_id,status,approved_at
                FROM public.aegis_endpoint_response_approve(
                  :tenant_id,:action_id,:actor)
            """), {"tenant_id":tenant_id,"action_id":replacement_request.action_id,"actor":approver})).one()
            await session.commit()
            assert approved.status == "approved_for_dispatch"
            assert approved.approved_at is not None

        async with provisioner_factory() as session:
            with pytest.raises(Exception, match="not approvable"):
                await session.execute(text("""
                    SELECT * FROM public.aegis_endpoint_response_approve(
                      :tenant_id,:action_id,:actor)
                """), {"tenant_id":tenant_id,"action_id":request.action_id,"actor":approver})

        async with admin_factory() as session:
            row = (await session.execute(text("""
                SELECT status,requested_by,approved_by
                FROM public.endpoint_response_actions WHERE id=:action_id
            """), {"action_id":replacement_request.action_id})).one()
            assert row.status == "approved_for_dispatch"
            assert row.requested_by == owner
            assert row.approved_by == approver
            audit = (await session.execute(text("""
                SELECT action FROM public.audit_events
                WHERE tenant_id=:tenant_id AND resource_type='endpoint_response_action'
                  AND resource_id=:resource_id ORDER BY occurred_at
            """), {"tenant_id":tenant_id,"resource_id":str(replacement_request.action_id)})).all()
            assert [item.action for item in audit] == [
                "endpoint.response.request","endpoint.response.approve"
            ]
            await session.commit()
    finally:
        await provisioner_engine.dispose()
        await admin_engine.dispose()

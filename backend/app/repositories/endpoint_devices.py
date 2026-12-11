"""Narrow database-function boundary for endpoint lifecycle operations."""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
from uuid import UUID
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


async def create_invitation(factory: async_sessionmaker[AsyncSession], *, tenant_id: UUID,
    actor: str, actor_type: str, request_id: UUID, digest: str, platform: str,
    expires_at: datetime) -> dict[str, object]:
    async with factory() as session:
        row = (await session.execute(text("""
          SELECT invitation_id,tenant_id,platform,expires_at
          FROM public.aegis_endpoint_create_invitation(
            :tenant_id,:actor,:actor_type,:request_id,:digest,:platform,:expires_at)
        """), {"tenant_id":tenant_id,"actor":actor,"actor_type":actor_type,
          "request_id":request_id,"digest":digest,"platform":platform,"expires_at":expires_at})).one()
        await session.commit()
        return {"id":row.invitation_id,"tenant_id":row.tenant_id,
          "platform":row.platform,"expires_at":row.expires_at}


async def redeem_invitation(factory: async_sessionmaker[AsyncSession], *, digest: str,
    platform: str, public_key_b64: str, fingerprint: str, hostname: str,
    agent_version: str) -> dict[str, object]:
    async with factory() as session:
        row = (await session.execute(text("""
          SELECT device_id,tenant_id,platform,hostname,agent_version
          FROM public.aegis_endpoint_redeem_invitation(
            :digest,:platform,:public_key_b64,:fingerprint,:hostname,:agent_version)
        """), {"digest":digest,"platform":platform,"public_key_b64":public_key_b64,
          "fingerprint":fingerprint,"hostname":hostname,"agent_version":agent_version})).one()
        await session.commit()
        return {"id":row.device_id,"tenant_id":row.tenant_id,"platform":row.platform,
          "hostname":row.hostname,"agent_version":row.agent_version}


async def get_active_device_key(factory: async_sessionmaker[AsyncSession], *,
    device_id: UUID) -> dict[str, object] | None:
    async with factory() as session:
        row = (await session.execute(text("""
          SELECT device_id,tenant_id,public_key_b64,status
          FROM public.aegis_endpoint_get_active_key(:device_id)
        """), {"device_id":device_id})).one_or_none()
        return None if row is None else {"id":row.device_id,"tenant_id":row.tenant_id,
          "public_key_b64":row.public_key_b64,"status":row.status}


async def accept_event(factory: async_sessionmaker[AsyncSession], *, device_id: UUID,
    sequence: int, event_id: UUID, event_type: str, observed_at: datetime,
    payload: dict[str, object], online_threshold_seconds: int = 120,
    stale_threshold_seconds: int = 900) -> dict[str, object]:
    """Persist a verified event and any recovery notification in one transaction."""
    if not 1 <= online_threshold_seconds <= 3600:
        raise ValueError("invalid online heartbeat threshold")
    if not online_threshold_seconds < stale_threshold_seconds <= 86400:
        raise ValueError("invalid stale heartbeat threshold")
    async with factory() as session:
        async with session.begin():
            row = (await session.execute(text("""
              SELECT device_id,tenant_id,event_id,sequence,received_at,previous_heartbeat_at
              FROM public.aegis_endpoint_accept_event_with_health(
                :device_id,:sequence,:event_id,:event_type,:observed_at,CAST(:payload AS jsonb))
            """), {"device_id":device_id,"sequence":sequence,"event_id":event_id,
              "event_type":event_type,"observed_at":observed_at,
              "payload":json.dumps(payload,separators=(",",":"),allow_nan=False)})).one()

            previous = row.previous_heartbeat_at
            if event_type == "heartbeat" and previous is not None:
                age_seconds = max(0.0, (row.received_at - previous).total_seconds())
                if age_seconds > online_threshold_seconds:
                    previous_health = "offline" if age_seconds > stale_threshold_seconds else "stale"
                    notification = {
                        "schema_version": 1,
                        "event_type": "endpoint.health.recovered",
                        "event_id": str(event_id),
                        "occurred_at": row.received_at.isoformat(),
                        "tenant_id": str(row.tenant_id),
                        "device_id": str(device_id),
                        "sequence": sequence,
                        "previous_health_status": previous_health,
                        "health_status": "online",
                    }
                    encoded = json.dumps(notification, ensure_ascii=False,
                        separators=(",",":"), sort_keys=True, allow_nan=False).encode("utf-8")
                    await session.execute(text("""
                      SELECT public.aegis_webhook_enqueue_endpoint_health(
                        :tenant_id,:device_id,:source_event_id,:event_type,
                        :idempotency_prefix,CAST(:payload AS jsonb),:payload_sha256)
                    """), {
                        "tenant_id": row.tenant_id,
                        "device_id": device_id,
                        "source_event_id": event_id,
                        "event_type": "endpoint.health.recovered",
                        "idempotency_prefix": f"epr:{device_id}:{event_id}",
                        "payload": encoded.decode("utf-8"),
                        "payload_sha256": hashlib.sha256(encoded).hexdigest(),
                    })
        return {"device_id":row.device_id,"tenant_id":row.tenant_id,
          "event_id":row.event_id,"sequence":row.sequence,"received_at":row.received_at}


async def revoke_device(factory: async_sessionmaker[AsyncSession], *, tenant_id: UUID,
    device_id: UUID, actor: str, actor_type: str, request_id: UUID) -> None:
    async with factory() as session:
        await session.execute(text("""
          SELECT public.aegis_endpoint_revoke_device(
            :tenant_id,:device_id,:actor,:actor_type,:request_id)
        """), {"tenant_id":tenant_id,"device_id":device_id,"actor":actor,
          "actor_type":actor_type,"request_id":request_id})
        await session.commit()


async def list_devices(factory: async_sessionmaker[AsyncSession], *, tenant_id: UUID,
    actor: str, limit: int = 100) -> list[dict[str, object]]:
    async with factory() as session:
        rows = (await session.execute(text("""
          SELECT device_id,platform,hostname,agent_version,status,enrolled_at,last_seen_at,
            last_sequence,revoked_at,last_event_type,last_event_received_at
          FROM public.aegis_endpoint_list_devices(:tenant_id,:actor,:limit)
        """), {"tenant_id":tenant_id,"actor":actor,"limit":limit})).all()
        heartbeats = (await session.execute(text("""
          SELECT device_id,last_heartbeat_at
          FROM public.aegis_endpoint_list_heartbeats(:tenant_id,:actor,:limit)
        """), {"tenant_id":tenant_id,"actor":actor,"limit":limit})).all()
        heartbeat_by_device = {row.device_id: row.last_heartbeat_at for row in heartbeats}
        return [{
          "device_id":row.device_id,"platform":row.platform,"hostname":row.hostname,
          "agent_version":row.agent_version,"status":row.status,"enrolled_at":row.enrolled_at,
          "last_seen_at":row.last_seen_at,"last_heartbeat_at":heartbeat_by_device.get(row.device_id),
          "last_sequence":row.last_sequence,"revoked_at":row.revoked_at,
          "last_event_type":row.last_event_type,"last_event_received_at":row.last_event_received_at,
        } for row in rows]

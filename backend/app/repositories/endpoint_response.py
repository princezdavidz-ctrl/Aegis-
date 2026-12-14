"""Narrow database-function boundary for endpoint response approvals."""
from __future__ import annotations

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


async def request_endpoint_isolation(
    factory: async_sessionmaker[AsyncSession], *, tenant_id: UUID,
    device_id: UUID, actor: str, reason: str,
) -> dict[str, object]:
    async with factory() as session:
        row = (await session.execute(text("""
            SELECT action_id,status,expires_at
            FROM public.aegis_endpoint_response_request(
              :tenant_id,:device_id,:actor,:reason)
        """), {"tenant_id":tenant_id,"device_id":device_id,"actor":actor,"reason":reason})).one()
        await session.commit()
        return {"action_id":row.action_id,"status":row.status,"expires_at":row.expires_at}


async def approve_endpoint_isolation(
    factory: async_sessionmaker[AsyncSession], *, tenant_id: UUID,
    action_id: UUID, actor: str,
) -> dict[str, object]:
    async with factory() as session:
        row = (await session.execute(text("""
            SELECT action_id,status,approved_at
            FROM public.aegis_endpoint_response_approve(:tenant_id,:action_id,:actor)
        """), {"tenant_id":tenant_id,"action_id":action_id,"actor":actor})).one()
        await session.commit()
        return {"action_id":row.action_id,"status":row.status,"approved_at":row.approved_at}


async def list_endpoint_response_actions(
    factory: async_sessionmaker[AsyncSession], *, tenant_id: UUID,
    actor: str, limit: int = 100,
) -> list[dict[str, object]]:
    async with factory() as session:
        rows = (await session.execute(text("""
            SELECT action_id,device_id,action,reason,status,requested_by,requested_at,
                   expires_at,approved_by,approved_at
            FROM public.aegis_endpoint_response_list(:tenant_id,:actor,:limit)
        """), {"tenant_id":tenant_id,"actor":actor,"limit":limit})).all()
        return [{
            "action_id":row.action_id,"device_id":row.device_id,"action":row.action,
            "reason":row.reason,"status":row.status,"requested_by":row.requested_by,
            "requested_at":row.requested_at,"expires_at":row.expires_at,
            "approved_by":row.approved_by,"approved_at":row.approved_at,
        } for row in rows]

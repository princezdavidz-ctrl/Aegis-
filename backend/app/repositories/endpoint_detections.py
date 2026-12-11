"""Narrow database-function boundary for endpoint detection findings."""
from __future__ import annotations

from typing import Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


DetectionStatus = Literal["all", "open", "acknowledged", "resolved"]


async def list_endpoint_detections(
    factory: async_sessionmaker[AsyncSession], *, tenant_id: UUID, actor: str,
    limit: int = 100, status: DetectionStatus = "open",
) -> list[dict[str, object]]:
    async with factory() as session:
        rows = (await session.execute(text("""
            SELECT detection_id,device_id,source_event_id,rule_id,severity,title,
                   description,evidence,status,detected_at,updated_at
            FROM public.aegis_endpoint_detection_list(
              :tenant_id,:actor,:limit,:status)
        """), {"tenant_id":tenant_id,"actor":actor,"limit":limit,"status":status})).all()
        return [{
            "detection_id":row.detection_id,"device_id":row.device_id,
            "source_event_id":row.source_event_id,"rule_id":row.rule_id,
            "severity":row.severity,"title":row.title,"description":row.description,
            "evidence":row.evidence,"status":row.status,
            "detected_at":row.detected_at,"updated_at":row.updated_at,
        } for row in rows]


async def update_endpoint_detection_status(
    factory: async_sessionmaker[AsyncSession], *, tenant_id: UUID,
    detection_id: UUID, actor: str, status: Literal["acknowledged","resolved"],
) -> bool:
    async with factory() as session:
        result = await session.execute(text("""
            SELECT public.aegis_endpoint_detection_update_status(
              :tenant_id,:detection_id,:actor,:status)
        """), {"tenant_id":tenant_id,"detection_id":detection_id,
               "actor":actor,"status":status})
        await session.commit()
        return bool(result.scalar_one())

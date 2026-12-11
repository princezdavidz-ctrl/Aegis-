"""Bounded, transactional endpoint process detection worker."""
from __future__ import annotations

import json
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.endpoint.detection_rules import evaluate_process_event


@dataclass(frozen=True, slots=True)
class EndpointDetectionBatchResult:
    processed: int
    detections_created: int


async def evaluate_endpoint_detection_batch(
    factory: async_sessionmaker[AsyncSession], *, batch_size: int = 50
) -> EndpointDetectionBatchResult:
    """Claim and process one batch; no external calls or cross-tenant inputs."""
    if not 1 <= batch_size <= 100:
        raise ValueError("batch_size must be between 1 and 100")
    processed = 0
    created = 0
    async with factory() as session:
        async with session.begin():
            rows = (await session.execute(text("""
                SELECT tenant_id,device_id,source_event_id,received_at,payload
                FROM public.aegis_endpoint_detection_claim_batch(:batch_size)
            """), {"batch_size": batch_size})).all()
            for row in rows:
                findings = evaluate_process_event(row.payload)
                result = await session.execute(text("""
                    SELECT public.aegis_endpoint_detection_finish(
                      :tenant_id,:device_id,:source_event_id,CAST(:findings AS jsonb))
                """), {
                    "tenant_id": row.tenant_id,
                    "device_id": row.device_id,
                    "source_event_id": row.source_event_id,
                    "findings": json.dumps(
                        findings,ensure_ascii=False,separators=(",",":"),
                        sort_keys=True,allow_nan=False
                    ),
                })
                created += int(result.scalar_one())
                processed += 1
    return EndpointDetectionBatchResult(processed=processed,detections_created=created)

"""Bounded endpoint health-transition evaluator.

This process never performs network I/O. It claims one bounded database batch,
creates deterministic outbox events in the same transaction, and returns.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import timezone

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


@dataclass(frozen=True, slots=True)
class EndpointHealthTransitionConfig:
    batch_size: int = 50
    online_threshold_seconds: int = 120
    stale_threshold_seconds: int = 900

    def validate(self) -> None:
        if not 1 <= self.batch_size <= 100:
            raise ValueError("batch_size must be between 1 and 100")
        if not 1 <= self.online_threshold_seconds <= 3600:
            raise ValueError("online threshold must be between 1 and 3600 seconds")
        if not self.online_threshold_seconds < self.stale_threshold_seconds <= 86400:
            raise ValueError("stale threshold must exceed online threshold and be <= 86400")


@dataclass(frozen=True, slots=True)
class EndpointHealthTransitionBatchResult:
    evaluated: int
    enqueued: int


async def evaluate_endpoint_health_batch(
    factory: async_sessionmaker[AsyncSession],
    config: EndpointHealthTransitionConfig = EndpointHealthTransitionConfig(),
) -> EndpointHealthTransitionBatchResult:
    """Evaluate one bounded batch and atomically enqueue subscribed transitions."""
    config.validate()
    evaluated = 0
    enqueued = 0
    async with factory() as session:
        async with session.begin():
            rows = (await session.execute(text("""
                SELECT device_id,tenant_id,source_event_id,
                       previous_health_status,health_status,heartbeat_at,evaluated_at
                FROM public.aegis_endpoint_health_transition_batch(
                    :batch_size,:online_threshold_seconds,:stale_threshold_seconds)
            """), {
                "batch_size": config.batch_size,
                "online_threshold_seconds": config.online_threshold_seconds,
                "stale_threshold_seconds": config.stale_threshold_seconds,
            })).all()
            evaluated = len(rows)
            for row in rows:
                if row.source_event_id is None:
                    raise RuntimeError("endpoint health transition has no source heartbeat")
                event_type = (
                    "endpoint.health.stale"
                    if row.health_status == "stale"
                    else "endpoint.health.offline"
                )
                payload = {
                    "schema_version": 1,
                    "event_type": event_type,
                    "event_id": f"{row.device_id}:{row.source_event_id}:{row.health_status}",
                    "occurred_at": row.evaluated_at.astimezone(timezone.utc).isoformat(),
                    "tenant_id": str(row.tenant_id),
                    "device_id": str(row.device_id),
                    "source_heartbeat_event_id": str(row.source_event_id),
                    "heartbeat_at": row.heartbeat_at.astimezone(timezone.utc).isoformat(),
                    "previous_health_status": row.previous_health_status,
                    "health_status": row.health_status,
                }
                encoded = json.dumps(
                    payload, ensure_ascii=False, separators=(",", ":"),
                    sort_keys=True, allow_nan=False,
                ).encode("utf-8")
                result = await session.execute(text("""
                    SELECT public.aegis_webhook_enqueue_endpoint_health(
                        :tenant_id,:device_id,:source_event_id,:event_type,
                        :idempotency_prefix,CAST(:payload AS jsonb),:payload_sha256)
                """), {
                    "tenant_id": row.tenant_id,
                    "device_id": row.device_id,
                    "source_event_id": row.source_event_id,
                    "event_type": event_type,
                    "idempotency_prefix": (
                        f"eph:{row.device_id}:{row.source_event_id}:{row.health_status}"
                    ),
                    "payload": encoded.decode("utf-8"),
                    "payload_sha256": hashlib.sha256(encoded).hexdigest(),
                })
                enqueued += int(result.scalar_one())
    return EndpointHealthTransitionBatchResult(evaluated=evaluated, enqueued=enqueued)

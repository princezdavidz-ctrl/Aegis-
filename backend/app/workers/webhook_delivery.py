"""Fail-closed async runtime for the durable webhook outbox worker.

The process requires an explicit environment opt-in AND the database-side
singleton switch. It uses a dedicated worker database login and never enables
outbound delivery itself.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import boto3
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.session import create_session_factory
from app.endpoint.webhook_secrets import (
    KMSWebhookSecretProvider,
    WebhookSecretEncryptionError,
)
from app.endpoint.webhook_transport import WebhookDeliveryResult, deliver_webhook_once

_LOG = logging.getLogger("aegis.webhook_worker")
_CLAIM_SQL = text("SELECT * FROM public.aegis_webhook_worker_claim(:batch_size)")
_FINISH_SQL = text("""
    SELECT public.aegis_webhook_worker_finish(
        :outbox_id, :lease_token, :outcome, :http_status, :error_code, :duration_ms
    )
""")


@dataclass(frozen=True)
class WorkerConfig:
    database_url: str
    aws_region: str | None
    batch_size: int = 10
    poll_seconds: float = 2.0
    concurrency: int = 5
    per_tenant_concurrency: int = 2

    @classmethod
    def from_environment(cls) -> "WorkerConfig":
        if os.getenv("AEGIS_WEBHOOK_WORKER_ENABLED", "").strip().lower() not in {"1", "true", "yes"}:
            raise RuntimeError("webhook worker process is disabled; explicit opt-in is required")
        database_url = os.getenv("AEGIS_WEBHOOK_WORKER_DATABASE_URL", "").strip()
        if not database_url.startswith("postgresql+asyncpg://"):
            raise RuntimeError("AEGIS_WEBHOOK_WORKER_DATABASE_URL must use PostgreSQL asyncpg")
        try:
            batch = int(os.getenv("AEGIS_WEBHOOK_WORKER_BATCH_SIZE", "10"))
            poll = float(os.getenv("AEGIS_WEBHOOK_WORKER_POLL_SECONDS", "2"))
            concurrency = int(os.getenv("AEGIS_WEBHOOK_WORKER_CONCURRENCY", "5"))
            tenant_concurrency = int(os.getenv("AEGIS_WEBHOOK_WORKER_TENANT_CONCURRENCY", "2"))
        except ValueError as exc:
            raise RuntimeError("invalid webhook worker numeric configuration") from exc
        if not 1 <= batch <= 50 or not 0.25 <= poll <= 60:
            raise RuntimeError("webhook worker batch/poll configuration is out of range")
        if not 1 <= concurrency <= 10 or not 1 <= tenant_concurrency <= 5:
            raise RuntimeError("webhook worker concurrency configuration is out of range")
        return cls(
            database_url=database_url,
            aws_region=os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION"),
            batch_size=batch,
            poll_seconds=poll,
            concurrency=concurrency,
            per_tenant_concurrency=tenant_concurrency,
        )


def _field(row: Any, name: str) -> Any:
    """Read a SQLAlchemy RowMapping or ordinary test mapping."""
    try:
        return row[name]
    except (KeyError, TypeError):
        return getattr(row, name)


def _serialize_payload(payload: Any) -> bytes:
    if not isinstance(payload, dict):
        raise ValueError("payload_must_be_object")
    body = json.dumps(
        payload, ensure_ascii=False, allow_nan=False,
        sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    if len(body) > 1_048_576:
        raise ValueError("payload_too_large")
    return body


def _finish_args(row: Any, result: WebhookDeliveryResult) -> dict[str, Any]:
    mapping = {
        "delivered": "delivered",
        "retry": "retryable",
        "dead_letter": "permanent",
    }
    return {
        "outbox_id": _field(row, "outbox_id"),
        "lease_token": _field(row, "lease_token"),
        "outcome": mapping[result.outcome],
        "http_status": result.http_status,
        "error_code": result.error_code,
        "duration_ms": min(600_000, max(0, result.duration_ms)),
    }


def _deliver_claimed(row: Any, kms_client: Any) -> WebhookDeliveryResult:
    started = time.monotonic()
    try:
        tenant_id = str(UUID(str(_field(row, "tenant_id"))))
        destination_id = str(UUID(str(_field(row, "destination_id"))))
        outbox_id = str(UUID(str(_field(row, "outbox_id"))))
        version = int(_field(row, "secret_version"))
        key_ref = _field(row, "secret_key_ref")
        if not isinstance(key_ref, str) or not key_ref.strip():
            raise WebhookSecretEncryptionError("missing key reference")
        provider = KMSWebhookSecretProvider(kms_client, key_ref)
        secret = provider.decrypt(
            bytes(_field(row, "secret_ciphertext")),
            tenant_id=tenant_id,
            destination_id=destination_id,
            secret_version=version,
        )
        body = _serialize_payload(_field(row, "payload"))
        return deliver_webhook_once(
            _field(row, "target_url"),
            secret=secret,
            body=body,
            # The outbox row UUID is the stable, globally unique delivery key.
            event_id=outbox_id,
            timestamp=int(time.time()),
        )
    except (WebhookSecretEncryptionError, ValueError, TypeError, KeyError):
        # Do not leak KMS errors, malformed payload details, or secret data.
        return WebhookDeliveryResult(
            "retry", None, "worker_preparation_error",
            int((time.monotonic() - started) * 1000),
        )
    except Exception:
        return WebhookDeliveryResult(
            "retry", None, "worker_preparation_error",
            int((time.monotonic() - started) * 1000),
        )


async def claim_batch(
    factory: async_sessionmaker[AsyncSession], batch_size: int,
) -> list[Any]:
    """Claim atomically; commit the lease before any external network activity."""
    async with factory() as session:
        result = await session.execute(_CLAIM_SQL, {"batch_size": batch_size})
        rows = list(result.mappings().all())
        await session.commit()
        return rows


async def finish_delivery(
    factory: async_sessionmaker[AsyncSession], row: Any,
    result: WebhookDeliveryResult,
) -> str:
    """Persist only the bounded result through the lease-checked DB function."""
    async with factory() as session:
        response = await session.execute(_FINISH_SQL, _finish_args(row, result))
        state = str(response.scalar_one())
        await session.commit()
        return state


async def process_batch(
    factory: async_sessionmaker[AsyncSession],
    kms_client: Any,
    rows: list[Any],
    *,
    concurrency: int = 5,
    per_tenant_concurrency: int = 2,
) -> list[str]:
    """Deliver a bounded batch with process-wide and per-tenant semaphores."""
    if not rows:
        return []
    global_limit = asyncio.Semaphore(concurrency)
    tenant_limits: dict[str, asyncio.Semaphore] = defaultdict(
        lambda: asyncio.Semaphore(per_tenant_concurrency)
    )

    async def process(row: Any) -> str:
        tenant_key = str(_field(row, "tenant_id"))
        async with global_limit, tenant_limits[tenant_key]:
            result = await asyncio.to_thread(_deliver_claimed, row, kms_client)
            try:
                state = await finish_delivery(factory, row, result)
            except Exception:
                # A failed completion leaves the lease to expire. The receiver
                # must honor the stable idempotency key if the POST succeeded.
                _LOG.warning("webhook result persistence failed; lease will expire")
                return "finish_error"
            if state == "lease_lost":
                _LOG.warning("webhook worker lost an expired delivery lease")
            return state

    return await asyncio.gather(*(process(row) for row in rows))


async def run_worker(
    config: WorkerConfig,
    *,
    stop_event: asyncio.Event | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    kms_client: Any | None = None,
) -> None:
    """Poll the database boundary until stopped; DB switch remains authoritative."""
    engine = None
    if session_factory is None:
        engine, session_factory = create_session_factory(config.database_url)
    kms = kms_client or boto3.client("kms", region_name=config.aws_region)
    stop = stop_event or asyncio.Event()
    try:
        while not stop.is_set():
            try:
                rows = await claim_batch(session_factory, config.batch_size)
                if rows:
                    await process_batch(
                        session_factory, kms, rows,
                        concurrency=config.concurrency,
                        per_tenant_concurrency=config.per_tenant_concurrency,
                    )
                    continue
            except Exception:
                # No connection details, payloads, destination URLs or secrets
                # are written to logs.
                _LOG.warning("webhook worker poll failed")
            try:
                await asyncio.wait_for(stop.wait(), timeout=config.poll_seconds)
            except TimeoutError:
                pass
    finally:
        if engine is not None:
            await engine.dispose()


async def main() -> None:
    logging.basicConfig(level=os.getenv("AEGIS_LOG_LEVEL", "INFO"))
    config = WorkerConfig.from_environment()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    await run_worker(config, stop_event=stop)


if __name__ == "__main__":
    asyncio.run(main())

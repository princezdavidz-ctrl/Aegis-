"""Bounded async orchestration for the isolated webhook outbox worker.

The database remains the authority for claiming, leases, retries and the
emergency switch. This module never enables delivery and performs no work
unless the database claim function returns leased rows.
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any, Callable
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.endpoint.webhook_secrets import (
    KMSWebhookSecretProvider,
    WebhookSecretEncryptionError,
)
from app.endpoint.webhook_transport import WebhookDeliveryResult, deliver_webhook_once

_MAX_BATCH_SIZE = 10
_MAX_CONCURRENCY = 4


@dataclass(frozen=True)
class WorkerBatchResult:
    claimed: int
    delivered: int
    retried: int
    dead_lettered: int
    lease_lost: int


def _json_body(payload: Any) -> bytes:
    """Serialize the durable event payload deterministically and within cap."""
    body = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True,
        allow_nan=False,
    ).encode("utf-8")
    if len(body) > 1_048_576:
        raise ValueError("payload_too_large")
    return body


class WebhookDeliveryWorker:
    """One-shot worker batch; scheduling/liveness belongs to the process host.

    Pass a provider configured with the same KMS key reference used to encrypt
    destination secrets. The worker checks that reference before decrypting.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        secret_provider: KMSWebhookSecretProvider,
        *,
        transport: Callable[..., WebhookDeliveryResult] = deliver_webhook_once,
        max_concurrency: int = _MAX_CONCURRENCY,
    ) -> None:
        if not 1 <= max_concurrency <= _MAX_CONCURRENCY:
            raise ValueError("max_concurrency must be between 1 and 4")
        self._sessions = session_factory
        self._secrets = secret_provider
        self._transport = transport
        self._max_concurrency = max_concurrency

    async def run_once(self, *, batch_size: int = _MAX_BATCH_SIZE) -> WorkerBatchResult:
        if not 1 <= batch_size <= _MAX_BATCH_SIZE:
            raise ValueError("batch_size must be between 1 and 10")

        # The SECURITY DEFINER function enforces the dedicated DB login role
        # and the global OFF-by-default delivery switch.
        async with self._sessions() as session:
            async with session.begin():
                result = await session.execute(
                    text("SELECT * FROM public.aegis_webhook_worker_claim(:batch_size)"),
                    {"batch_size": batch_size},
                )
                jobs = [dict(row._mapping) for row in result.fetchall()]

        if not jobs:
            return WorkerBatchResult(0, 0, 0, 0, 0)

        semaphore = asyncio.Semaphore(self._max_concurrency)

        async def process(job: dict[str, Any]) -> str:
            async with semaphore:
                outcome = await self._deliver(job)
                return await self._finish(job, outcome)

        states = await asyncio.gather(*(process(job) for job in jobs))
        return WorkerBatchResult(
            claimed=len(jobs),
            delivered=states.count("delivered"),
            retried=states.count("retry_wait"),
            dead_lettered=states.count("dead_letter"),
            lease_lost=states.count("lease_lost"),
        )

    async def _deliver(self, job: dict[str, Any]) -> WebhookDeliveryResult:
        started = time.monotonic()
        # Re-check the global and tenant controls immediately before secret
        # decryption and network I/O. A kill-switch change after claim therefore
        # prevents this job from opening an outbound connection.
        async with self._sessions() as gate_session:
            allowed = await gate_session.scalar(
                text("""
                    SELECT public.aegis_webhook_worker_authorize_delivery(
                        :outbox_id, :lease_token
                    )
                """),
                {
                    "outbox_id": UUID(str(job["outbox_id"])),
                    "lease_token": UUID(str(job["lease_token"])),
                },
            )
        if not allowed:
            return WebhookDeliveryResult(
                "retry", None, "delivery_paused",
                int((time.monotonic() - started) * 1000),
            )
        try:
            if job["secret_key_ref"] != self._secrets.key_id:
                return WebhookDeliveryResult(
                    "dead_letter", None, "kms_key_reference_mismatch",
                    int((time.monotonic() - started) * 1000),
                )
            secret = self._secrets.decrypt(
                bytes(job["secret_ciphertext"]),
                tenant_id=str(job["tenant_id"]),
                destination_id=str(job["destination_id"]),
                secret_version=int(job["secret_version"]),
            )
            body = _json_body(job["payload"])
        except (WebhookSecretEncryptionError, ValueError, TypeError, KeyError):
            # Do not log exception strings or secret material. A malformed
            # envelope/context or payload cannot be repaired by retrying.
            return WebhookDeliveryResult(
                "dead_letter", None, "secret_or_payload_invalid",
                int((time.monotonic() - started) * 1000),
            )
        except Exception:
            # KMS/provider availability failures are retryable, with a stable
            # code that contains no provider response or sensitive detail.
            return WebhookDeliveryResult(
                "retry", None, "kms_unavailable",
                int((time.monotonic() - started) * 1000),
            )

        return await asyncio.to_thread(
            self._transport,
            str(job["target_url"]),
            secret=secret,
            body=body,
            event_id=str(job["outbox_id"]),
            timestamp=int(time.time()),
        )

    async def _finish(self, job: dict[str, Any], result: WebhookDeliveryResult) -> str:
        outcome = {
            "delivered": "delivered",
            "retry": "retryable",
            "dead_letter": "permanent",
        }.get(result.outcome, "retryable")
        async with self._sessions() as session:
            async with session.begin():
                status = await session.scalar(
                    text("""
                        SELECT public.aegis_webhook_worker_finish(
                            :outbox_id, :lease_token, :outcome,
                            :http_status, :error_code, :duration_ms
                        )
                    """),
                    {
                        "outbox_id": UUID(str(job["outbox_id"])),
                        "lease_token": UUID(str(job["lease_token"])),
                        "outcome": outcome,
                        "http_status": result.http_status,
                        "error_code": result.error_code,
                        "duration_ms": max(0, min(600000, result.duration_ms)),
                    },
                )
        return str(status)

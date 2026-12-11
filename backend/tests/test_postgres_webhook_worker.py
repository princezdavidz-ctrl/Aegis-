"""PostgreSQL tests for the isolated, fail-closed webhook worker role."""
from __future__ import annotations

import os

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

WORKER_URL = os.getenv("AEGIS_TEST_WEBHOOK_WORKER_DATABASE_URL")
ADMIN_URL = os.getenv("AEGIS_TEST_ADMIN_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not WORKER_URL or not ADMIN_URL,
    reason="PostgreSQL webhook worker integration URLs are not configured",
)


@pytest.mark.asyncio
async def test_worker_has_only_function_access_and_claim_is_disabled_by_default() -> None:
    worker_engine = create_async_engine(WORKER_URL)
    admin_engine = create_async_engine(ADMIN_URL)
    try:
        async with worker_engine.connect() as connection:
            assert await connection.scalar(text("SELECT session_user")) == "aegis_webhook_worker"
            has_table_access = await connection.scalar(text("""
                SELECT has_table_privilege(
                    current_user, 'public.endpoint_webhook_outbox', 'SELECT'
                )
            """))
            assert has_table_access is False

            with pytest.raises(DBAPIError):
                await connection.execute(text(
                    "SELECT count(*) FROM public.endpoint_webhook_outbox"
                ))
            await connection.rollback()

            # Function EXECUTE is granted, but the database kill switch is OFF.
            claimed = (await connection.execute(text(
                "SELECT * FROM public.aegis_webhook_worker_claim(5)"
            ))).all()
            assert claimed == []

            with pytest.raises(DBAPIError):
                await connection.execute(text("""
                    UPDATE public.endpoint_webhook_delivery_control
                    SET enabled = true WHERE singleton = true
                """))
            await connection.rollback()

        async with admin_engine.begin() as connection:
            enabled = await connection.scalar(text("""
                SELECT enabled
                FROM public.endpoint_webhook_delivery_control
                WHERE singleton = true
            """))
            assert enabled is False
    finally:
        await worker_engine.dispose()
        await admin_engine.dispose()

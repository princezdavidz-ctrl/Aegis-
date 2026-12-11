"""Add tenant webhook delivery quotas and a pre-send emergency gate.

The global control row remains OFF by default. The worker must call the
pre-send gate immediately before decrypting a secret or opening a socket.
"""
from alembic import op

revision = "0017_webhook_delivery_safeguards"
down_revision = "0016_webhook_worker_boundary"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE public.endpoint_webhook_delivery_attempt_events
        DROP CONSTRAINT ck_webhook_attempt_event
    """)
    op.execute("""
        ALTER TABLE public.endpoint_webhook_delivery_attempt_events
        ADD CONSTRAINT ck_webhook_attempt_event
        CHECK (event_type IN (
            'started', 'authorized', 'delivered', 'retry', 'dead_letter', 'cancelled'
        ))
    """)
    op.execute("""
        CREATE TABLE public.endpoint_webhook_tenant_delivery_limits (
            tenant_id uuid PRIMARY KEY REFERENCES public.tenants(id) ON DELETE RESTRICT,
            enabled boolean NOT NULL DEFAULT true,
            max_per_minute integer NOT NULL DEFAULT 60,
            max_inflight integer NOT NULL DEFAULT 10,
            updated_at timestamptz NOT NULL DEFAULT now(),
            updated_by varchar(128),
            CONSTRAINT ck_webhook_tenant_rate CHECK (max_per_minute BETWEEN 1 AND 10000),
            CONSTRAINT ck_webhook_tenant_inflight CHECK (max_inflight BETWEEN 1 AND 100)
        )
    """)
    op.execute("""
        ALTER TABLE public.endpoint_webhook_tenant_delivery_limits
        ENABLE ROW LEVEL SECURITY
    """)
    op.execute("""
        ALTER TABLE public.endpoint_webhook_tenant_delivery_limits
        FORCE ROW LEVEL SECURITY
    """)
    op.execute("""
        CREATE POLICY endpoint_webhook_tenant_limits_manager_read
        ON public.endpoint_webhook_tenant_delivery_limits
        FOR SELECT
        USING (
            tenant_id = nullif(current_setting('aegis.tenant_id', true), '')::uuid
            AND EXISTS (
                SELECT 1 FROM public.tenant_memberships m
                WHERE m.tenant_id = endpoint_webhook_tenant_delivery_limits.tenant_id
                  AND m.subject = current_setting('aegis.subject', true)
                  AND m.status = 'active'
                  AND m.role IN ('tenant_admin', 'security_manager')
            )
        )
    """)
    op.execute("""
        CREATE POLICY endpoint_webhook_tenant_limits_migrator_manage
        ON public.endpoint_webhook_tenant_delivery_limits
        FOR ALL TO aegis_migrator USING (true) WITH CHECK (true)
    """)
    op.execute("""
        ALTER TABLE public.endpoint_webhook_tenant_delivery_limits
        OWNER TO aegis_migrator
    """)
    op.execute("""
        REVOKE ALL ON public.endpoint_webhook_tenant_delivery_limits
        FROM PUBLIC, aegis_runtime, aegis_provisioner, aegis_ingestor,
             aegis_webhook_worker
    """)

    op.execute("""
        CREATE FUNCTION public.aegis_webhook_worker_authorize_delivery(
            p_outbox_id uuid, p_lease_token uuid
        ) RETURNS boolean
        LANGUAGE plpgsql SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $function$
        DECLARE
            v_tenant_id uuid;
            v_enabled boolean;
            v_max_per_minute integer;
            v_max_inflight integer;
            v_recent_attempts bigint;
            v_inflight bigint;
        BEGIN
            IF session_user <> 'aegis_webhook_worker' THEN
                RAISE EXCEPTION 'webhook worker role required' USING ERRCODE = '42501';
            END IF;

            SELECT o.tenant_id INTO v_tenant_id
            FROM public.endpoint_webhook_outbox o
            WHERE o.id = p_outbox_id
              AND o.status = 'processing'
              AND o.lease_token = p_lease_token
              AND o.lease_expires_at > now();
            IF NOT FOUND THEN
                RETURN false;
            END IF;

            -- Global OFF switch is checked at the last possible DB boundary.
            IF NOT EXISTS (
                SELECT 1 FROM public.endpoint_webhook_delivery_control c
                WHERE c.singleton = true AND c.enabled = true
            ) THEN
                RETURN false;
            END IF;

            SELECT COALESCE(l.enabled, true),
                   COALESCE(l.max_per_minute, 60),
                   COALESCE(l.max_inflight, 10)
              INTO v_enabled, v_max_per_minute, v_max_inflight
            FROM (SELECT v_tenant_id AS tenant_id) t
            LEFT JOIN public.endpoint_webhook_tenant_delivery_limits l
              ON l.tenant_id = t.tenant_id;
            IF NOT v_enabled THEN
                RETURN false;
            END IF;

            -- Serialize quota decisions per tenant to avoid concurrent workers
            -- all passing the same rate check. Count completed attempt outcomes,
            -- not the whole batch's pre-created "started" events.
            PERFORM pg_advisory_xact_lock(hashtextextended(v_tenant_id::text, 0));
            SELECT count(*) INTO v_recent_attempts
            FROM public.endpoint_webhook_delivery_attempt_events e
            WHERE e.tenant_id = v_tenant_id
              AND e.event_type = 'authorized'
              AND e.occurred_at > now() - interval '1 minute';
            IF v_recent_attempts >= v_max_per_minute THEN
                RETURN false;
            END IF;

            SELECT count(*) INTO v_inflight
            FROM public.endpoint_webhook_delivery_attempt_events a
            WHERE a.tenant_id = v_tenant_id
              AND a.event_type = 'authorized'
              AND a.occurred_at > now() - interval '10 minutes'
              AND NOT EXISTS (
                  SELECT 1
                  FROM public.endpoint_webhook_delivery_attempt_events done
                  WHERE done.outbox_id = a.outbox_id
                    AND done.attempt_number = a.attempt_number
                    AND done.event_type IN ('delivered', 'retry', 'dead_letter', 'cancelled')
              );
            IF v_inflight >= v_max_inflight THEN
                RETURN false;
            END IF;

            -- Reserve quota atomically while holding the tenant advisory lock.
            INSERT INTO public.endpoint_webhook_delivery_attempt_events(
                tenant_id, outbox_id, attempt_number, event_type
            )
            SELECT o.tenant_id, o.id, o.attempt_count, 'authorized'
            FROM public.endpoint_webhook_outbox o
            WHERE o.id = p_outbox_id;

            RETURN true;
        END
        $function$
    """)
    signature = "aegis_webhook_worker_authorize_delivery(uuid,uuid)"
    op.execute(f"ALTER FUNCTION public.{signature} OWNER TO aegis_migrator")
    op.execute(f"REVOKE ALL ON FUNCTION public.{signature} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION public.{signature} TO aegis_webhook_worker")


def downgrade() -> None:
    op.execute("""
        DROP FUNCTION IF EXISTS
        public.aegis_webhook_worker_authorize_delivery(uuid,uuid)
    """)
    op.execute("""
        DROP TABLE IF EXISTS public.endpoint_webhook_tenant_delivery_limits
    """)

"""Add a fail-closed worker boundary for durable webhook delivery.

The worker role receives EXECUTE on two SECURITY DEFINER functions only. The
global switch defaults off; no HTTP delivery is activated by this migration.
"""
from alembic import op

revision = "0016_webhook_worker_boundary"
down_revision = "0015_webhook_destination_id"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE public.endpoint_webhook_delivery_control (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            enabled boolean NOT NULL DEFAULT false,
            lease_seconds integer NOT NULL DEFAULT 60,
            max_attempts integer NOT NULL DEFAULT 25,
            updated_at timestamptz NOT NULL DEFAULT now(),
            updated_by varchar(128),
            CONSTRAINT ck_webhook_control_lease CHECK (lease_seconds BETWEEN 10 AND 600),
            CONSTRAINT ck_webhook_control_attempts CHECK (max_attempts BETWEEN 1 AND 25)
        )
    """)
    op.execute("""
        INSERT INTO public.endpoint_webhook_delivery_control(singleton, enabled)
        VALUES (true, false)
    """)
    op.execute("""
        CREATE TABLE public.endpoint_webhook_delivery_attempt_events (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES public.tenants(id) ON DELETE RESTRICT,
            outbox_id uuid NOT NULL REFERENCES public.endpoint_webhook_outbox(id) ON DELETE RESTRICT,
            attempt_number integer NOT NULL,
            event_type varchar(16) NOT NULL,
            occurred_at timestamptz NOT NULL DEFAULT now(),
            http_status smallint,
            error_code varchar(64),
            duration_ms integer,
            CONSTRAINT ck_webhook_attempt_number CHECK (attempt_number BETWEEN 1 AND 25),
            CONSTRAINT ck_webhook_attempt_event CHECK (
                event_type IN ('started', 'delivered', 'retry', 'dead_letter', 'cancelled')
            ),
            CONSTRAINT ck_webhook_attempt_http CHECK (
                http_status IS NULL OR http_status BETWEEN 100 AND 599
            ),
            CONSTRAINT ck_webhook_attempt_error CHECK (
                error_code IS NULL OR error_code ~ '^[a-z][a-z0-9_.-]{0,63}$'
            ),
            CONSTRAINT ck_webhook_attempt_duration CHECK (
                duration_ms IS NULL OR duration_ms BETWEEN 0 AND 600000
            )
        )
    """)
    op.execute("""
        CREATE INDEX ix_webhook_attempt_events_tenant_outbox
        ON public.endpoint_webhook_delivery_attempt_events
            (tenant_id, outbox_id, occurred_at DESC)
    """)
    op.execute("""
        CREATE FUNCTION public.aegis_webhook_reject_attempt_mutation()
        RETURNS trigger LANGUAGE plpgsql
        SET search_path = pg_catalog, public, pg_temp
        AS $function$
        BEGIN
            RAISE EXCEPTION 'webhook delivery attempt events are append-only';
        END
        $function$
    """)
    op.execute("""
        CREATE TRIGGER endpoint_webhook_attempts_append_only
        BEFORE UPDATE OR DELETE ON public.endpoint_webhook_delivery_attempt_events
        FOR EACH ROW EXECUTE FUNCTION public.aegis_webhook_reject_attempt_mutation()
    """)

    for table in ("endpoint_webhook_delivery_control", "endpoint_webhook_delivery_attempt_events"):
        op.execute(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY {table}_migrator_manage ON public.{table} FOR ALL TO aegis_migrator USING (true) WITH CHECK (true)")
        op.execute(f"ALTER TABLE public.{table} OWNER TO aegis_migrator")
        op.execute(f"REVOKE ALL ON public.{table} FROM PUBLIC, aegis_runtime, aegis_provisioner, aegis_ingestor, aegis_webhook_worker")

    op.execute("""
        CREATE POLICY endpoint_webhook_attempts_manager_read
        ON public.endpoint_webhook_delivery_attempt_events
        FOR SELECT
        USING (
            tenant_id = nullif(current_setting('aegis.tenant_id', true), '')::uuid
            AND EXISTS (
                SELECT 1 FROM public.tenant_memberships m
                WHERE m.tenant_id = endpoint_webhook_delivery_attempt_events.tenant_id
                  AND m.subject = current_setting('aegis.subject', true)
                  AND m.status = 'active'
                  AND m.role IN ('tenant_admin', 'security_manager')
            )
        )
    """)

    op.execute("""
        CREATE FUNCTION public.aegis_webhook_worker_claim(p_batch_size integer)
        RETURNS TABLE(
            outbox_id uuid, tenant_id uuid, destination_id uuid,
            target_url varchar, event_type varchar, idempotency_key varchar,
            payload jsonb, attempt_number integer, lease_token uuid,
            lease_expires_at timestamptz, secret_ciphertext bytea,
            secret_key_ref varchar, secret_version integer
        )
        LANGUAGE plpgsql SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $function$
        DECLARE
            v_item record;
            v_updated public.endpoint_webhook_outbox%ROWTYPE;
            v_lease_seconds integer;
            v_max_attempts integer;
        BEGIN
            IF session_user <> 'aegis_webhook_worker' THEN
                RAISE EXCEPTION 'webhook worker role required' USING ERRCODE = '42501';
            END IF;
            IF p_batch_size IS NULL OR p_batch_size NOT BETWEEN 1 AND 50 THEN
                RAISE EXCEPTION 'invalid webhook claim batch size' USING ERRCODE = '22023';
            END IF;
            SELECT c.lease_seconds, c.max_attempts
              INTO v_lease_seconds, v_max_attempts
            FROM public.endpoint_webhook_delivery_control c
            WHERE c.singleton = true AND c.enabled = true;
            IF NOT FOUND THEN
                RETURN;
            END IF;

            WITH expired AS (
                UPDATE public.endpoint_webhook_outbox o
                SET status = 'dead_letter',
                    lease_token = NULL,
                    lease_expires_at = NULL,
                    last_error_code = 'lease_expired_max_attempts',
                    updated_at = now()
                WHERE o.status = 'processing'
                  AND o.lease_expires_at < now()
                  AND o.attempt_count >= v_max_attempts
                RETURNING o.tenant_id, o.id, o.attempt_count
            )
            INSERT INTO public.endpoint_webhook_delivery_attempt_events(
                tenant_id, outbox_id, attempt_number, event_type, error_code
            )
            SELECT tenant_id, id, attempt_count, 'dead_letter',
                   'lease_expired_max_attempts'
            FROM expired;

            FOR v_item IN
                SELECT o.id
                FROM public.endpoint_webhook_outbox o
                JOIN public.endpoint_webhook_destinations d
                  ON d.tenant_id = o.tenant_id AND d.id = o.destination_id
                WHERE d.status = 'active'
                  AND o.attempt_count < v_max_attempts
                  AND (
                    (o.status IN ('pending', 'retry_wait') AND o.next_attempt_at <= now())
                    OR (o.status = 'processing' AND o.lease_expires_at < now())
                  )
                ORDER BY o.next_attempt_at, o.created_at, o.id
                FOR UPDATE OF o SKIP LOCKED
                LIMIT p_batch_size
            LOOP
                UPDATE public.endpoint_webhook_outbox o
                SET status = 'processing',
                    attempt_count = o.attempt_count + 1,
                    lease_token = gen_random_uuid(),
                    lease_expires_at = now() + make_interval(secs => v_lease_seconds),
                    updated_at = now()
                WHERE o.id = v_item.id
                RETURNING o.* INTO v_updated;

                INSERT INTO public.endpoint_webhook_delivery_attempt_events(
                    tenant_id, outbox_id, attempt_number, event_type
                ) VALUES (
                    v_updated.tenant_id, v_updated.id, v_updated.attempt_count, 'started'
                );

                RETURN QUERY
                SELECT v_updated.id, v_updated.tenant_id, v_updated.destination_id,
                       d.target_url, v_updated.event_type, v_updated.idempotency_key,
                       v_updated.payload, v_updated.attempt_count, v_updated.lease_token,
                       v_updated.lease_expires_at, d.secret_ciphertext,
                       d.secret_key_ref, d.secret_version
                FROM public.endpoint_webhook_destinations d
                WHERE d.tenant_id = v_updated.tenant_id
                  AND d.id = v_updated.destination_id
                  AND d.status = 'active';
            END LOOP;
        END
        $function$
    """)

    op.execute("""
        CREATE FUNCTION public.aegis_webhook_worker_finish(
            p_outbox_id uuid, p_lease_token uuid, p_outcome text,
            p_http_status smallint, p_error_code text, p_duration_ms integer
        ) RETURNS text
        LANGUAGE plpgsql SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $function$
        DECLARE
            v_item public.endpoint_webhook_outbox%ROWTYPE;
            v_max_attempts integer;
            v_next_status text;
            v_delay integer;
            v_event text;
        BEGIN
            IF session_user <> 'aegis_webhook_worker' THEN
                RAISE EXCEPTION 'webhook worker role required' USING ERRCODE = '42501';
            END IF;
            IF p_outcome IS NULL OR p_outcome NOT IN ('delivered', 'retryable', 'permanent')
               OR (p_http_status IS NOT NULL AND p_http_status NOT BETWEEN 100 AND 599)
               OR (p_error_code IS NOT NULL AND p_error_code !~ '^[a-z][a-z0-9_.-]{0,63}$')
               OR (p_duration_ms IS NOT NULL AND p_duration_ms NOT BETWEEN 0 AND 600000)
            THEN
                RAISE EXCEPTION 'invalid webhook delivery result' USING ERRCODE = '22023';
            END IF;

            SELECT o.* INTO v_item
            FROM public.endpoint_webhook_outbox o
            WHERE o.id = p_outbox_id AND o.status = 'processing'
              AND o.lease_token = p_lease_token
              AND o.lease_expires_at > now()
            FOR UPDATE;
            IF NOT FOUND THEN
                RETURN 'lease_lost';
            END IF;
            SELECT c.max_attempts INTO v_max_attempts
            FROM public.endpoint_webhook_delivery_control c
            WHERE c.singleton = true;

            IF p_outcome = 'delivered' THEN
                v_next_status := 'delivered';
                v_event := 'delivered';
            ELSIF p_outcome = 'retryable' AND v_item.attempt_count < v_max_attempts THEN
                v_next_status := 'retry_wait';
                v_event := 'retry';
            ELSE
                v_next_status := 'dead_letter';
                v_event := 'dead_letter';
            END IF;

            v_delay := LEAST(900, 5 * power(2, LEAST(v_item.attempt_count - 1, 8))::integer);
            UPDATE public.endpoint_webhook_outbox o
            SET status = v_next_status,
                next_attempt_at = CASE WHEN v_next_status = 'retry_wait'
                    THEN now() + make_interval(secs => v_delay) ELSE o.next_attempt_at END,
                delivered_at = CASE WHEN v_next_status = 'delivered' THEN now() ELSE NULL END,
                last_http_status = p_http_status,
                last_error_code = p_error_code,
                lease_token = NULL,
                lease_expires_at = NULL,
                updated_at = now()
            WHERE o.id = p_outbox_id;

            INSERT INTO public.endpoint_webhook_delivery_attempt_events(
                tenant_id, outbox_id, attempt_number, event_type,
                http_status, error_code, duration_ms
            ) VALUES (
                v_item.tenant_id, v_item.id, v_item.attempt_count, v_event,
                p_http_status, p_error_code, p_duration_ms
            );
            RETURN v_next_status;
        END
        $function$
    """)

    for signature in (
        "aegis_webhook_worker_claim(integer)",
        "aegis_webhook_worker_finish(uuid,uuid,text,smallint,text,integer)",
    ):
        op.execute(f"ALTER FUNCTION public.{signature} OWNER TO aegis_migrator")
        op.execute(f"REVOKE ALL ON FUNCTION public.{signature} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION public.{signature} TO aegis_webhook_worker")


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS public.aegis_webhook_worker_finish(uuid,uuid,text,smallint,text,integer)")
    op.execute("DROP FUNCTION IF EXISTS public.aegis_webhook_worker_claim(integer)")
    op.execute("DROP TRIGGER IF EXISTS endpoint_webhook_attempts_append_only ON public.endpoint_webhook_delivery_attempt_events")
    op.execute("DROP FUNCTION IF EXISTS public.aegis_webhook_reject_attempt_mutation()")
    op.execute("DROP TABLE IF EXISTS public.endpoint_webhook_delivery_attempt_events")
    op.execute("DROP TABLE IF EXISTS public.endpoint_webhook_delivery_control")

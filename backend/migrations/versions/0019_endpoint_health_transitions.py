"""Persist and evaluate endpoint health transitions without outbound delivery.

The device row is the serialization point shared with accepted heartbeats.
The evaluator returns a bounded batch while retaining row locks in the caller's
transaction; the repository enqueues each event before committing.
"""
from alembic import op

revision = "0019_endpoint_health_transitions"
down_revision = "0018_endpoint_health_webhooks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE public.endpoint_devices
          ADD COLUMN last_heartbeat_at timestamptz,
          ADD COLUMN last_heartbeat_event_id uuid
    """)
    op.execute("""
        UPDATE public.endpoint_devices d
        SET last_heartbeat_at = (
              SELECT e.received_at FROM public.endpoint_events e
              WHERE e.device_id=d.id AND e.tenant_id=d.tenant_id
                AND e.event_type='heartbeat'
              ORDER BY e.received_at DESC,e.event_id DESC LIMIT 1
            ),
            last_heartbeat_event_id = (
              SELECT e.event_id FROM public.endpoint_events e
              WHERE e.device_id=d.id AND e.tenant_id=d.tenant_id
                AND e.event_type='heartbeat'
              ORDER BY e.received_at DESC,e.event_id DESC LIMIT 1
            )
        WHERE EXISTS (
          SELECT 1 FROM public.endpoint_events e
          WHERE e.device_id=d.id AND e.tenant_id=d.tenant_id
            AND e.event_type='heartbeat'
        )
    """)
    op.execute("""
        CREATE INDEX ix_endpoint_devices_health_due
        ON public.endpoint_devices (last_heartbeat_at,id)
        WHERE status='active' AND last_heartbeat_at IS NOT NULL
    """)
    op.execute("""
        CREATE TABLE public.endpoint_health_state (
          tenant_id uuid NOT NULL REFERENCES public.tenants(id) ON DELETE RESTRICT,
          device_id uuid PRIMARY KEY REFERENCES public.endpoint_devices(id) ON DELETE RESTRICT,
          health_status varchar(16) NOT NULL DEFAULT 'online',
          last_transition_at timestamptz NOT NULL DEFAULT now(),
          last_evaluated_heartbeat_at timestamptz,
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT ck_endpoint_health_status
            CHECK (health_status IN ('online','stale','offline')),
          CONSTRAINT uq_endpoint_health_tenant_device UNIQUE (tenant_id,device_id)
        )
    """)
    op.execute("ALTER TABLE public.endpoint_health_state ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.endpoint_health_state FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY endpoint_health_state_migrator_manage
        ON public.endpoint_health_state FOR ALL TO aegis_migrator
        USING (true) WITH CHECK (true)
    """)
    op.execute("ALTER TABLE public.endpoint_health_state OWNER TO aegis_migrator")
    op.execute("REVOKE ALL ON public.endpoint_health_state FROM PUBLIC,aegis_runtime,aegis_provisioner,aegis_ingestor,aegis_webhook_worker")

    op.execute("""
        CREATE OR REPLACE FUNCTION public.aegis_endpoint_accept_event_with_health(
            p_device_id uuid, p_sequence bigint, p_event_id uuid, p_event_type text,
            p_observed_at timestamptz, p_payload jsonb
        ) RETURNS TABLE(
            device_id uuid, tenant_id uuid, event_id uuid, sequence bigint,
            received_at timestamptz, previous_heartbeat_at timestamptz
        )
        LANGUAGE plpgsql SECURITY DEFINER
        SET search_path=pg_catalog,public,pg_temp
        AS $function$
        DECLARE
            v_device public.endpoint_devices%ROWTYPE;
            v_now timestamptz := clock_timestamp();
            v_previous_heartbeat timestamptz;
        BEGIN
            IF p_device_id IS NULL OR p_sequence IS NULL OR p_sequence < 1
              OR p_event_id IS NULL OR p_event_type IS NULL
              OR p_event_type NOT IN ('heartbeat','inventory','process','service',
                'package','security_posture','file_integrity','os_security_event')
              OR p_observed_at IS NULL OR p_payload IS NULL
              OR octet_length(p_payload::text)>32768
            THEN
              RAISE EXCEPTION 'invalid endpoint event' USING ERRCODE='22023';
            END IF;
            SELECT * INTO v_device FROM public.endpoint_devices d
              WHERE d.id=p_device_id AND d.status='active' FOR UPDATE;
            IF NOT FOUND THEN
              RAISE EXCEPTION 'endpoint unavailable' USING ERRCODE='P0002';
            END IF;
            IF p_sequence <= v_device.last_sequence THEN
              RAISE EXCEPTION 'endpoint sequence replay' USING ERRCODE='23505';
            END IF;
            v_previous_heartbeat := v_device.last_heartbeat_at;
            UPDATE public.endpoint_devices
              SET last_sequence=p_sequence,last_seen_at=v_now,
                  last_heartbeat_at=CASE WHEN p_event_type='heartbeat' THEN v_now ELSE last_heartbeat_at END,
                  last_heartbeat_event_id=CASE WHEN p_event_type='heartbeat' THEN p_event_id ELSE last_heartbeat_event_id END
              WHERE id=p_device_id;
            INSERT INTO public.endpoint_events(
              id,tenant_id,device_id,event_id,sequence,event_type,
              observed_at,received_at,payload
            ) VALUES (
              gen_random_uuid(),v_device.tenant_id,p_device_id,p_event_id,p_sequence,
              p_event_type,p_observed_at,v_now,p_payload
            );
            IF p_event_type='heartbeat' THEN
              INSERT INTO public.endpoint_health_state(
                tenant_id,device_id,health_status,last_transition_at,
                last_evaluated_heartbeat_at,updated_at
              ) VALUES (v_device.tenant_id,p_device_id,'online',v_now,v_now,v_now)
              ON CONFLICT ON CONSTRAINT endpoint_health_state_pkey DO UPDATE
                SET health_status='online',
                    last_transition_at=CASE
                      WHEN public.endpoint_health_state.health_status <> 'online'
                      THEN EXCLUDED.last_transition_at
                      ELSE public.endpoint_health_state.last_transition_at END,
                    last_evaluated_heartbeat_at=EXCLUDED.last_evaluated_heartbeat_at,
                    updated_at=EXCLUDED.updated_at;
            END IF;
            RETURN QUERY SELECT p_device_id,v_device.tenant_id,p_event_id,
              p_sequence,v_now,v_previous_heartbeat;
        END
        $function$
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION public.aegis_webhook_enqueue_endpoint_health(
            p_tenant_id uuid, p_device_id uuid, p_source_event_id uuid,
            p_event_type text, p_idempotency_prefix text,
            p_payload jsonb, p_payload_sha256 text
        ) RETURNS integer
        LANGUAGE plpgsql SECURITY DEFINER
        SET search_path=pg_catalog,public,pg_temp
        AS $function$
        DECLARE v_inserted integer;
        BEGIN
            IF session_user <> 'aegis_provisioner' THEN
              RAISE EXCEPTION 'endpoint provisioner role required' USING ERRCODE='42501';
            END IF;
            IF p_tenant_id IS NULL OR p_device_id IS NULL OR p_source_event_id IS NULL
              OR p_event_type IS NULL OR p_event_type NOT IN ('endpoint.health.recovered','endpoint.health.stale','endpoint.health.offline')
              OR p_idempotency_prefix IS NULL
              OR length(p_idempotency_prefix) NOT BETWEEN 1 AND 90
              OR p_payload IS NULL OR jsonb_typeof(p_payload) <> 'object'
              OR octet_length(p_payload::text)>1048576
              OR p_payload_sha256 IS NULL OR p_payload_sha256 !~ '^[0-9a-f]{64}$'
            THEN
              RAISE EXCEPTION 'invalid endpoint health notification' USING ERRCODE='22023';
            END IF;
            IF NOT EXISTS (
              SELECT 1 FROM public.endpoint_devices d
              JOIN public.endpoint_events e
                ON e.device_id=d.id AND e.tenant_id=d.tenant_id
              WHERE d.id=p_device_id AND d.tenant_id=p_tenant_id
                AND e.event_id=p_source_event_id AND e.event_type='heartbeat'
            ) THEN
              RAISE EXCEPTION 'source heartbeat not found' USING ERRCODE='P0002';
            END IF;
            INSERT INTO public.endpoint_webhook_outbox(
              tenant_id,destination_id,source_event_id,event_type,
              idempotency_key,payload,payload_sha256
            )
            SELECT p_tenant_id,d.id,p_source_event_id,p_event_type,
              p_idempotency_prefix || ':' || d.id::text,p_payload,p_payload_sha256
            FROM public.endpoint_webhook_destinations d
            WHERE d.tenant_id=p_tenant_id AND d.status='active'
              AND d.event_types @> ARRAY[p_event_type]::text[]
            ON CONFLICT (tenant_id,idempotency_key) DO NOTHING;
            GET DIAGNOSTICS v_inserted = ROW_COUNT;
            RETURN v_inserted;
        END
        $function$
    """)
    op.execute("""
        CREATE FUNCTION public.aegis_endpoint_health_transition_batch(
            p_batch_size integer, p_online_threshold_seconds integer,
            p_stale_threshold_seconds integer
        ) RETURNS TABLE(
            device_id uuid, tenant_id uuid, source_event_id uuid,
            previous_health_status text, health_status text,
            heartbeat_at timestamptz, evaluated_at timestamptz
        )
        LANGUAGE plpgsql SECURITY DEFINER
        SET search_path=pg_catalog,public,pg_temp
        AS $function$
        DECLARE
            v_device record;
            v_next_status text;
            v_now timestamptz;
        BEGIN
            IF session_user <> 'aegis_provisioner' THEN
              RAISE EXCEPTION 'endpoint provisioner role required' USING ERRCODE='42501';
            END IF;
            IF p_batch_size IS NULL OR p_batch_size NOT BETWEEN 1 AND 100
              OR p_online_threshold_seconds IS NULL
              OR p_online_threshold_seconds NOT BETWEEN 1 AND 3600
              OR p_stale_threshold_seconds IS NULL
              OR p_stale_threshold_seconds <= p_online_threshold_seconds
              OR p_stale_threshold_seconds > 86400
            THEN
              RAISE EXCEPTION 'invalid endpoint health evaluation bounds' USING ERRCODE='22023';
            END IF;
            FOR v_device IN
              SELECT d.id,d.tenant_id,d.last_heartbeat_at,d.last_heartbeat_event_id,
                     COALESCE(h.health_status,'online') AS current_status
              FROM public.endpoint_devices d
              LEFT JOIN public.endpoint_health_state h
                ON h.device_id=d.id AND h.tenant_id=d.tenant_id
              WHERE d.status='active' AND d.last_heartbeat_at IS NOT NULL
                AND (
                  (COALESCE(h.health_status,'online')='online'
                    AND d.last_heartbeat_at <= clock_timestamp()
                      - make_interval(secs => p_online_threshold_seconds))
                  OR
                  (h.health_status='stale'
                    AND d.last_heartbeat_at <= clock_timestamp()
                      - make_interval(secs => p_stale_threshold_seconds))
                )
              ORDER BY d.last_heartbeat_at,d.id
              LIMIT p_batch_size
              FOR UPDATE OF d SKIP LOCKED
            LOOP
              v_now := clock_timestamp();
              v_next_status := CASE WHEN v_device.current_status='online'
                                    THEN 'stale' ELSE 'offline' END;
              INSERT INTO public.endpoint_health_state(
                tenant_id,device_id,health_status,last_transition_at,
                last_evaluated_heartbeat_at,updated_at
              ) VALUES (
                v_device.tenant_id,v_device.id,v_next_status,v_now,
                v_device.last_heartbeat_at,v_now
              )
              ON CONFLICT ON CONSTRAINT endpoint_health_state_pkey DO UPDATE SET
                health_status=EXCLUDED.health_status,
                last_transition_at=EXCLUDED.last_transition_at,
                last_evaluated_heartbeat_at=EXCLUDED.last_evaluated_heartbeat_at,
                updated_at=EXCLUDED.updated_at;
              device_id := v_device.id;
              tenant_id := v_device.tenant_id;
              source_event_id := v_device.last_heartbeat_event_id;
              previous_health_status := v_device.current_status;
              health_status := v_next_status;
              heartbeat_at := v_device.last_heartbeat_at;
              evaluated_at := v_now;
              RETURN NEXT;
            END LOOP;
        END
        $function$
    """)
    for signature in (
        "aegis_endpoint_accept_event_with_health(uuid,bigint,uuid,text,timestamptz,jsonb)",
        "aegis_webhook_enqueue_endpoint_health(uuid,uuid,uuid,text,text,jsonb,text)",
        "aegis_endpoint_health_transition_batch(integer,integer,integer)",
    ):
        op.execute(f"ALTER FUNCTION public.{signature} OWNER TO aegis_migrator")
        op.execute(f"REVOKE ALL ON FUNCTION public.{signature} FROM PUBLIC")
    op.execute("""
        GRANT EXECUTE ON FUNCTION public.aegis_endpoint_health_transition_batch(integer,integer,integer)
        TO aegis_provisioner
    """)
    op.execute("""
        GRANT EXECUTE ON FUNCTION public.aegis_webhook_enqueue_endpoint_health(uuid,uuid,uuid,text,text,jsonb,text)
        TO aegis_provisioner
    """)


def downgrade() -> None:
    # Restore the exact 0018 function contracts before dropping the columns
    # and state table introduced by this revision.
    op.execute("""
        CREATE OR REPLACE FUNCTION public.aegis_endpoint_accept_event_with_health(
            p_device_id uuid, p_sequence bigint, p_event_id uuid, p_event_type text,
            p_observed_at timestamptz, p_payload jsonb
        ) RETURNS TABLE(
            device_id uuid, tenant_id uuid, event_id uuid, sequence bigint,
            received_at timestamptz, previous_heartbeat_at timestamptz
        )
        LANGUAGE plpgsql SECURITY DEFINER
        SET search_path=pg_catalog,public,pg_temp
        AS $function$
        DECLARE
            v_device public.endpoint_devices%ROWTYPE;
            v_now timestamptz := clock_timestamp();
            v_previous_heartbeat timestamptz;
        BEGIN
            IF p_device_id IS NULL OR p_sequence IS NULL OR p_sequence < 1
              OR p_event_id IS NULL OR p_event_type IS NULL
              OR p_event_type NOT IN ('heartbeat','inventory','process','service',
                'package','security_posture','file_integrity','os_security_event')
              OR p_observed_at IS NULL OR p_payload IS NULL
              OR octet_length(p_payload::text)>32768
            THEN RAISE EXCEPTION 'invalid endpoint event' USING ERRCODE='22023'; END IF;
            SELECT * INTO v_device FROM public.endpoint_devices d
              WHERE d.id=p_device_id AND d.status='active' FOR UPDATE;
            IF NOT FOUND THEN RAISE EXCEPTION 'endpoint unavailable' USING ERRCODE='P0002'; END IF;
            IF p_sequence <= v_device.last_sequence THEN
              RAISE EXCEPTION 'endpoint sequence replay' USING ERRCODE='23505'; END IF;
            IF p_event_type='heartbeat' THEN
              SELECT max(e.received_at) INTO v_previous_heartbeat
              FROM public.endpoint_events e
              WHERE e.device_id=p_device_id AND e.event_type='heartbeat';
            END IF;
            UPDATE public.endpoint_devices SET last_sequence=p_sequence,last_seen_at=v_now
              WHERE id=p_device_id;
            INSERT INTO public.endpoint_events(
              id,tenant_id,device_id,event_id,sequence,event_type,observed_at,received_at,payload
            ) VALUES (
              gen_random_uuid(),v_device.tenant_id,p_device_id,p_event_id,p_sequence,
              p_event_type,p_observed_at,v_now,p_payload
            );
            RETURN QUERY SELECT p_device_id,v_device.tenant_id,p_event_id,p_sequence,v_now,v_previous_heartbeat;
        END
        $function$
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION public.aegis_webhook_enqueue_endpoint_health(
            p_tenant_id uuid, p_device_id uuid, p_source_event_id uuid,
            p_event_type text, p_idempotency_prefix text,
            p_payload jsonb, p_payload_sha256 text
        ) RETURNS integer
        LANGUAGE plpgsql SECURITY DEFINER
        SET search_path=pg_catalog,public,pg_temp
        AS $function$
        DECLARE v_inserted integer;
        BEGIN
            IF session_user <> 'aegis_provisioner' THEN
              RAISE EXCEPTION 'endpoint provisioner role required' USING ERRCODE='42501';
            END IF;
            IF p_tenant_id IS NULL OR p_device_id IS NULL OR p_source_event_id IS NULL
              OR p_event_type IS NULL OR p_event_type <> 'endpoint.health.recovered'
              OR p_idempotency_prefix IS NULL
              OR length(p_idempotency_prefix) NOT BETWEEN 1 AND 90
              OR p_payload IS NULL OR jsonb_typeof(p_payload) <> 'object'
              OR octet_length(p_payload::text)>1048576
              OR p_payload_sha256 IS NULL OR p_payload_sha256 !~ '^[0-9a-f]{64}$'
            THEN RAISE EXCEPTION 'invalid endpoint health notification' USING ERRCODE='22023'; END IF;
            IF NOT EXISTS (
              SELECT 1 FROM public.endpoint_events e
              WHERE e.tenant_id=p_tenant_id AND e.device_id=p_device_id
                AND e.event_id=p_source_event_id AND e.event_type='heartbeat'
            ) THEN RAISE EXCEPTION 'source heartbeat not found' USING ERRCODE='P0002'; END IF;
            INSERT INTO public.endpoint_webhook_outbox(
              tenant_id,destination_id,source_event_id,event_type,
              idempotency_key,payload,payload_sha256
            )
            SELECT p_tenant_id,d.id,p_source_event_id,p_event_type,
              p_idempotency_prefix || ':' || d.id::text,p_payload,p_payload_sha256
            FROM public.endpoint_webhook_destinations d
            WHERE d.tenant_id=p_tenant_id AND d.status='active'
              AND d.event_types @> ARRAY[p_event_type]::text[]
            ON CONFLICT (tenant_id,idempotency_key) DO NOTHING;
            GET DIAGNOSTICS v_inserted = ROW_COUNT;
            RETURN v_inserted;
        END
        $function$
    """)
    for signature in (
        "aegis_endpoint_accept_event_with_health(uuid,bigint,uuid,text,timestamptz,jsonb)",
        "aegis_webhook_enqueue_endpoint_health(uuid,uuid,uuid,text,text,jsonb,text)",
    ):
        op.execute(f"ALTER FUNCTION public.{signature} OWNER TO aegis_migrator")
        op.execute(f"REVOKE ALL ON FUNCTION public.{signature} FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION public.aegis_endpoint_accept_event_with_health(uuid,bigint,uuid,text,timestamptz,jsonb) TO aegis_provisioner")
    op.execute("GRANT EXECUTE ON FUNCTION public.aegis_webhook_enqueue_endpoint_health(uuid,uuid,uuid,text,text,jsonb,text) TO aegis_provisioner")
    op.execute("DROP FUNCTION IF EXISTS public.aegis_endpoint_health_transition_batch(integer,integer,integer)")
    op.execute("DROP INDEX IF EXISTS public.ix_endpoint_devices_health_due")
    op.execute("DROP TABLE IF EXISTS public.endpoint_health_state")
    op.execute("ALTER TABLE public.endpoint_devices DROP COLUMN IF EXISTS last_heartbeat_event_id")
    op.execute("ALTER TABLE public.endpoint_devices DROP COLUMN IF EXISTS last_heartbeat_at")

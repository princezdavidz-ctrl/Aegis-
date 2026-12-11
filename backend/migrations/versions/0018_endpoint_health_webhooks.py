"""Enqueue endpoint recovery alerts atomically with verified heartbeat ingestion.

Only a transition from stale/offline to online emits an alert. Destination
subscription, tenant binding, idempotency and outbox insertion stay in the
same database transaction as the accepted signed event.
"""
from alembic import op

revision = "0018_endpoint_health_webhooks"
down_revision = "0017_webhook_delivery_safeguards"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION public.aegis_endpoint_accept_event_with_health(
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
            IF p_event_type='heartbeat' THEN
              SELECT max(e.received_at) INTO v_previous_heartbeat
              FROM public.endpoint_events e
              WHERE e.device_id=p_device_id AND e.event_type='heartbeat';
            END IF;
            UPDATE public.endpoint_devices
              SET last_sequence=p_sequence,last_seen_at=v_now
              WHERE id=p_device_id;
            INSERT INTO public.endpoint_events(
              id,tenant_id,device_id,event_id,sequence,event_type,
              observed_at,received_at,payload
            ) VALUES (
              gen_random_uuid(),v_device.tenant_id,p_device_id,p_event_id,p_sequence,
              p_event_type,p_observed_at,v_now,p_payload
            );
            RETURN QUERY SELECT p_device_id,v_device.tenant_id,p_event_id,
              p_sequence,v_now,v_previous_heartbeat;
        END
        $function$
    """)
    signature = "aegis_endpoint_accept_event_with_health(uuid,bigint,uuid,text,timestamptz,jsonb)"
    op.execute(f"ALTER FUNCTION public.{signature} OWNER TO aegis_migrator")
    op.execute(f"REVOKE ALL ON FUNCTION public.{signature} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION public.{signature} TO aegis_provisioner")

    op.execute("""
        CREATE FUNCTION public.aegis_webhook_enqueue_endpoint_health(
            p_tenant_id uuid, p_device_id uuid, p_source_event_id uuid,
            p_event_type text, p_idempotency_prefix text,
            p_payload jsonb, p_payload_sha256 text
        ) RETURNS integer
        LANGUAGE plpgsql SECURITY DEFINER
        SET search_path=pg_catalog,public,pg_temp
        AS $function$
        DECLARE
            v_inserted integer;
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
            THEN
              RAISE EXCEPTION 'invalid endpoint health notification' USING ERRCODE='22023';
            END IF;
            IF NOT EXISTS (
              SELECT 1 FROM public.endpoint_events e
              WHERE e.tenant_id=p_tenant_id AND e.device_id=p_device_id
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
    signature = "aegis_webhook_enqueue_endpoint_health(uuid,uuid,uuid,text,text,jsonb,text)"
    op.execute(f"ALTER FUNCTION public.{signature} OWNER TO aegis_migrator")
    op.execute(f"REVOKE ALL ON FUNCTION public.{signature} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION public.{signature} TO aegis_provisioner")


def downgrade() -> None:
    op.execute("REVOKE ALL ON FUNCTION public.aegis_webhook_enqueue_endpoint_health(uuid,uuid,uuid,text,text,jsonb,text) FROM PUBLIC,aegis_provisioner")
    op.execute("DROP FUNCTION IF EXISTS public.aegis_webhook_enqueue_endpoint_health(uuid,uuid,uuid,text,text,jsonb,text)")
    op.execute("REVOKE ALL ON FUNCTION public.aegis_endpoint_accept_event_with_health(uuid,bigint,uuid,text,timestamptz,jsonb) FROM PUBLIC,aegis_provisioner")
    op.execute("DROP FUNCTION IF EXISTS public.aegis_endpoint_accept_event_with_health(uuid,bigint,uuid,text,timestamptz,jsonb)")

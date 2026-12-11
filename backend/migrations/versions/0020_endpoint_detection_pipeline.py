"""Add a tenant-scoped endpoint process detection pipeline."""
from alembic import op

revision = "0020_endpoint_detection_pipeline"
down_revision = "0019_endpoint_health_transitions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE public.endpoint_detection_event_state (
          tenant_id uuid NOT NULL REFERENCES public.tenants(id) ON DELETE RESTRICT,
          device_id uuid NOT NULL REFERENCES public.endpoint_devices(id) ON DELETE RESTRICT,
          source_event_id uuid NOT NULL,
          processed_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY (tenant_id,device_id,source_event_id)
        )
    """)
    op.execute("ALTER TABLE public.endpoint_detection_event_state ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.endpoint_detection_event_state FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY endpoint_detection_state_migrator_manage
        ON public.endpoint_detection_event_state FOR ALL TO aegis_migrator
        USING (true) WITH CHECK (true)
    """)
    op.execute("ALTER TABLE public.endpoint_detection_event_state OWNER TO aegis_migrator")
    op.execute("""
        CREATE TABLE public.endpoint_detections (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL REFERENCES public.tenants(id) ON DELETE RESTRICT,
          device_id uuid NOT NULL REFERENCES public.endpoint_devices(id) ON DELETE RESTRICT,
          source_event_id uuid NOT NULL,
          rule_id varchar(96) NOT NULL,
          severity varchar(16) NOT NULL,
          title varchar(160) NOT NULL,
          description varchar(1000) NOT NULL,
          evidence jsonb NOT NULL DEFAULT '{}'::jsonb,
          status varchar(16) NOT NULL DEFAULT 'open',
          detected_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT ck_endpoint_detection_severity
            CHECK (severity IN ('low','medium','high','critical')),
          CONSTRAINT ck_endpoint_detection_status
            CHECK (status IN ('open','acknowledged','resolved')),
          CONSTRAINT ck_endpoint_detection_evidence_object
            CHECK (jsonb_typeof(evidence)='object' AND octet_length(evidence::text)<=8192),
          CONSTRAINT uq_endpoint_detection_source_rule
            UNIQUE (tenant_id,device_id,source_event_id,rule_id)
        )
    """)
    op.execute("CREATE INDEX ix_endpoint_detections_tenant_status_detected ON public.endpoint_detections(tenant_id,status,detected_at DESC)")
    op.execute("CREATE INDEX ix_endpoint_detections_device_detected ON public.endpoint_detections(tenant_id,device_id,detected_at DESC)")
    op.execute("ALTER TABLE public.endpoint_detections ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.endpoint_detections FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY endpoint_detections_manager_read
        ON public.endpoint_detections FOR SELECT TO aegis_migrator
        USING (true)
    """)
    op.execute("""
        CREATE POLICY endpoint_detections_migrator_manage
        ON public.endpoint_detections FOR ALL TO aegis_migrator
        USING (true) WITH CHECK (true)
    """)
    op.execute("ALTER TABLE public.endpoint_detections OWNER TO aegis_migrator")
    op.execute("REVOKE ALL ON public.endpoint_detection_event_state,public.endpoint_detections FROM PUBLIC,aegis_runtime,aegis_provisioner,aegis_ingestor,aegis_webhook_worker")
    op.execute("""
        CREATE POLICY audit_events_endpoint_detection_migrator_append
        ON public.audit_events FOR INSERT TO aegis_migrator
        WITH CHECK (
          resource_type='endpoint_detection' AND EXISTS (
            SELECT 1 FROM public.endpoint_detections x
            WHERE x.id::text=audit_events.resource_id
              AND x.tenant_id=audit_events.tenant_id
          )
        )
    """)

    op.execute("""
        CREATE FUNCTION public.aegis_endpoint_detection_claim_batch(p_batch_size integer)
        RETURNS TABLE(tenant_id uuid,device_id uuid,source_event_id uuid,
                      received_at timestamptz,payload jsonb)
        LANGUAGE plpgsql SECURITY DEFINER
        SET search_path=pg_catalog,public,pg_temp
        AS $function$
        BEGIN
          IF session_user <> 'aegis_provisioner' THEN
            RAISE EXCEPTION 'endpoint provisioner role required' USING ERRCODE='42501';
          END IF;
          IF p_batch_size IS NULL OR p_batch_size NOT BETWEEN 1 AND 100 THEN
            RAISE EXCEPTION 'invalid endpoint detection batch size' USING ERRCODE='22023';
          END IF;
          RETURN QUERY
          SELECT e.tenant_id,e.device_id,e.event_id,e.received_at,e.payload
          FROM public.endpoint_events e
          JOIN public.endpoint_devices d
            ON d.id=e.device_id AND d.tenant_id=e.tenant_id AND d.status='active'
          WHERE e.event_type='process'
            AND NOT EXISTS (
              SELECT 1 FROM public.endpoint_detection_event_state s
              WHERE s.tenant_id=e.tenant_id AND s.source_event_id=e.event_id
            )
          ORDER BY e.received_at,e.id
          LIMIT p_batch_size
          FOR UPDATE OF e SKIP LOCKED;
        END
        $function$
    """)
    op.execute("""
        CREATE FUNCTION public.aegis_endpoint_detection_finish(
          p_tenant_id uuid,p_device_id uuid,p_source_event_id uuid,p_findings jsonb
        ) RETURNS integer
        LANGUAGE plpgsql SECURITY DEFINER
        SET search_path=pg_catalog,public,pg_temp
        AS $function$
        DECLARE v_item jsonb; v_count integer := 0; v_inserted integer := 0;
        BEGIN
          IF session_user <> 'aegis_provisioner' THEN
            RAISE EXCEPTION 'endpoint provisioner role required' USING ERRCODE='42501';
          END IF;
          IF p_tenant_id IS NULL OR p_device_id IS NULL OR p_source_event_id IS NULL
            OR p_findings IS NULL OR jsonb_typeof(p_findings)<>'array'
          THEN RAISE EXCEPTION 'invalid endpoint detection result' USING ERRCODE='22023'; END IF;
          IF jsonb_array_length(p_findings)>50 THEN
            RAISE EXCEPTION 'too many endpoint detection findings' USING ERRCODE='22023'; END IF;
          IF NOT EXISTS (
            SELECT 1 FROM public.endpoint_events e
            JOIN public.endpoint_devices d
              ON d.id=e.device_id AND d.tenant_id=e.tenant_id
            WHERE e.tenant_id=p_tenant_id AND e.device_id=p_device_id
              AND e.event_id=p_source_event_id AND e.event_type='process'
          ) THEN RAISE EXCEPTION 'source process event not found' USING ERRCODE='P0002'; END IF;
          FOR v_item IN SELECT value FROM jsonb_array_elements(p_findings)
          LOOP
            IF jsonb_typeof(v_item)<>'object'
              OR coalesce(v_item->>'rule_id','') !~ '^[a-z][a-z0-9_.-]{2,95}$'
              OR coalesce(v_item->>'severity','') NOT IN ('low','medium','high','critical')
              OR length(coalesce(v_item->>'title','')) NOT BETWEEN 1 AND 160
              OR length(coalesce(v_item->>'description','')) NOT BETWEEN 1 AND 1000
              OR jsonb_typeof(v_item->'evidence') IS DISTINCT FROM 'object'
              OR octet_length((v_item->'evidence')::text)>8192
            THEN RAISE EXCEPTION 'invalid endpoint detection finding' USING ERRCODE='22023'; END IF;
            INSERT INTO public.endpoint_detections(
              tenant_id,device_id,source_event_id,rule_id,severity,title,description,evidence
            ) VALUES (
              p_tenant_id,p_device_id,p_source_event_id,v_item->>'rule_id',
              v_item->>'severity',v_item->>'title',v_item->>'description',v_item->'evidence'
            ) ON CONFLICT (tenant_id,device_id,source_event_id,rule_id) DO NOTHING;
            GET DIAGNOSTICS v_inserted = ROW_COUNT;
            v_count := v_count + v_inserted;
          END LOOP;
          INSERT INTO public.endpoint_detection_event_state(
            tenant_id,device_id,source_event_id,processed_at
          ) VALUES (p_tenant_id,p_device_id,p_source_event_id,clock_timestamp())
          ON CONFLICT (tenant_id,device_id,source_event_id) DO NOTHING;
          RETURN v_count;
        END
        $function$
    """)
    op.execute("""
        CREATE FUNCTION public.aegis_endpoint_detection_list(
          p_tenant_id uuid,p_actor text,p_limit integer,p_status text
        ) RETURNS TABLE(
          detection_id uuid,device_id uuid,source_event_id uuid,rule_id text,
          severity text,title text,description text,evidence jsonb,status text,
          detected_at timestamptz,updated_at timestamptz
        )
        LANGUAGE plpgsql SECURITY DEFINER
        SET search_path=pg_catalog,public,pg_temp
        AS $function$
        BEGIN
          IF p_tenant_id IS NULL OR p_actor IS NULL OR length(btrim(p_actor)) NOT BETWEEN 1 AND 128
            OR p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 200
            OR p_status IS NULL OR p_status NOT IN ('all','open','acknowledged','resolved')
          THEN RAISE EXCEPTION 'invalid endpoint detection query' USING ERRCODE='22023'; END IF;
          IF NOT EXISTS (
            SELECT 1 FROM public.tenant_memberships m
            WHERE m.tenant_id=p_tenant_id AND m.subject=p_actor AND m.status='active'
              AND m.role IN ('tenant_admin','security_manager')
          ) THEN RAISE EXCEPTION 'endpoint manager role required' USING ERRCODE='42501'; END IF;
          RETURN QUERY
          SELECT x.id,x.device_id,x.source_event_id,x.rule_id::text,x.severity::text,
            x.title::text,x.description::text,x.evidence,x.status::text,x.detected_at,x.updated_at
          FROM public.endpoint_detections x
          WHERE x.tenant_id=p_tenant_id
            AND (p_status='all' OR x.status=p_status)
          ORDER BY x.detected_at DESC,x.id
          LIMIT p_limit;
        END
        $function$
    """)
    op.execute("""
        CREATE FUNCTION public.aegis_endpoint_detection_update_status(
          p_tenant_id uuid,p_detection_id uuid,p_actor text,p_status text
        ) RETURNS boolean
        LANGUAGE plpgsql SECURITY DEFINER
        SET search_path=pg_catalog,public,pg_temp
        AS $function$
        DECLARE v_rows integer; v_detection public.endpoint_detections%ROWTYPE;
        BEGIN
          IF p_tenant_id IS NULL OR p_detection_id IS NULL OR p_actor IS NULL
            OR p_status IS NULL OR p_status NOT IN ('acknowledged','resolved')
          THEN RAISE EXCEPTION 'invalid endpoint detection status update' USING ERRCODE='22023'; END IF;
          IF NOT EXISTS (
            SELECT 1 FROM public.tenant_memberships m
            WHERE m.tenant_id=p_tenant_id AND m.subject=p_actor AND m.status='active'
              AND m.role IN ('tenant_admin','security_manager')
          ) THEN RAISE EXCEPTION 'endpoint manager role required' USING ERRCODE='42501'; END IF;
          UPDATE public.endpoint_detections
          SET status=p_status,updated_at=clock_timestamp()
          WHERE tenant_id=p_tenant_id AND id=p_detection_id
            AND status NOT IN ('resolved',p_status)
          RETURNING * INTO v_detection;
          GET DIAGNOSTICS v_rows=ROW_COUNT;
          IF v_rows=1 THEN
            INSERT INTO public.audit_events(
              event_id,tenant_id,occurred_at,actor_subject,actor_type,action,
              resource_type,resource_id,outcome,authorization_reason,correlation_id
            ) VALUES (
              gen_random_uuid(),p_tenant_id,clock_timestamp(),p_actor,'user',
              CASE WHEN p_status='acknowledged' THEN 'endpoint.detection.acknowledge'
                   ELSE 'endpoint.detection.resolve' END,
              'endpoint_detection',v_detection.id::text,'succeeded','granted',gen_random_uuid()
            );
          END IF;
          RETURN v_rows=1;
        END
        $function$
    """)
    for signature in (
      "aegis_endpoint_detection_claim_batch(integer)",
      "aegis_endpoint_detection_finish(uuid,uuid,uuid,jsonb)",
      "aegis_endpoint_detection_list(uuid,text,integer,text)",
      "aegis_endpoint_detection_update_status(uuid,uuid,text,text)",
    ):
      op.execute(f"ALTER FUNCTION public.{signature} OWNER TO aegis_migrator")
      op.execute(f"REVOKE ALL ON FUNCTION public.{signature} FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION public.aegis_endpoint_detection_claim_batch(integer) TO aegis_provisioner")
    op.execute("GRANT EXECUTE ON FUNCTION public.aegis_endpoint_detection_finish(uuid,uuid,uuid,jsonb) TO aegis_provisioner")
    op.execute("GRANT EXECUTE ON FUNCTION public.aegis_endpoint_detection_list(uuid,text,integer,text) TO aegis_provisioner")
    op.execute("GRANT EXECUTE ON FUNCTION public.aegis_endpoint_detection_update_status(uuid,uuid,text,text) TO aegis_provisioner")


def downgrade() -> None:
    for signature in (
      "aegis_endpoint_detection_update_status(uuid,uuid,text,text)",
      "aegis_endpoint_detection_list(uuid,text,integer,text)",
      "aegis_endpoint_detection_finish(uuid,uuid,uuid,jsonb)",
      "aegis_endpoint_detection_claim_batch(integer)",
    ):
      op.execute(f"DROP FUNCTION IF EXISTS public.{signature}")
    op.execute("DROP POLICY IF EXISTS audit_events_endpoint_detection_migrator_append ON public.audit_events")
    op.execute("DROP TABLE IF EXISTS public.endpoint_detections")
    op.execute("DROP TABLE IF EXISTS public.endpoint_detection_event_state")

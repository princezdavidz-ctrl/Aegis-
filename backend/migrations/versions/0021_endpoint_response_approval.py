"""Add two-person approval records for endpoint containment requests."""
from alembic import op

revision = "0021_endpoint_response_approval"
down_revision = "0020_endpoint_detection_pipeline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
      CREATE TABLE public.endpoint_response_actions (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        tenant_id uuid NOT NULL REFERENCES public.tenants(id) ON DELETE RESTRICT,
        device_id uuid NOT NULL REFERENCES public.endpoint_devices(id) ON DELETE RESTRICT,
        action varchar(24) NOT NULL,
        reason varchar(1000) NOT NULL,
        status varchar(32) NOT NULL DEFAULT 'pending_approval',
        requested_by varchar(128) NOT NULL,
        requested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        expires_at timestamptz NOT NULL,
        approved_by varchar(128),
        approved_at timestamptz,
        CONSTRAINT ck_endpoint_response_action_kind CHECK (action IN ('isolate')),
        CONSTRAINT ck_endpoint_response_action_status CHECK
          (status IN ('pending_approval','approved_for_dispatch','rejected','expired')),
        CONSTRAINT ck_endpoint_response_action_reason CHECK
          (length(btrim(reason)) BETWEEN 10 AND 1000),
        CONSTRAINT ck_endpoint_response_action_approver CHECK
          ((approved_by IS NULL AND approved_at IS NULL) OR
           (approved_by IS NOT NULL AND approved_at IS NOT NULL)),
        CONSTRAINT ck_endpoint_response_action_distinct_approver CHECK
          (approved_by IS NULL OR approved_by <> requested_by)
      )
    """)
    op.execute("CREATE INDEX ix_endpoint_response_actions_tenant_status ON public.endpoint_response_actions(tenant_id,status,requested_at DESC)")
    op.execute("CREATE INDEX ix_endpoint_response_actions_device ON public.endpoint_response_actions(tenant_id,device_id,requested_at DESC)")
    op.execute("ALTER TABLE public.endpoint_response_actions ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.endpoint_response_actions FORCE ROW LEVEL SECURITY")
    op.execute("""
      CREATE POLICY endpoint_response_actions_migrator_manage
      ON public.endpoint_response_actions FOR ALL TO aegis_migrator
      USING (true) WITH CHECK (true)
    """)
    op.execute("ALTER TABLE public.endpoint_response_actions OWNER TO aegis_migrator")
    op.execute("REVOKE ALL ON public.endpoint_response_actions FROM PUBLIC,aegis_runtime,aegis_provisioner,aegis_ingestor,aegis_webhook_worker")
    op.execute("""
      CREATE POLICY audit_events_endpoint_response_migrator_append
      ON public.audit_events FOR INSERT TO aegis_migrator
      WITH CHECK (
        resource_type='endpoint_response_action' AND EXISTS (
          SELECT 1 FROM public.endpoint_response_actions a
          WHERE a.id::text=audit_events.resource_id
            AND a.tenant_id=audit_events.tenant_id
        )
      )
    """)

    op.execute("""
      CREATE FUNCTION public.aegis_endpoint_response_request(
        p_tenant_id uuid,p_device_id uuid,p_actor text,p_reason text
      ) RETURNS TABLE(action_id uuid,status text,expires_at timestamptz)
      LANGUAGE plpgsql SECURITY DEFINER
      SET search_path=pg_catalog,public,pg_temp
      AS $function$
      DECLARE v_id uuid; v_expiry timestamptz;
      BEGIN
        IF p_tenant_id IS NULL OR p_device_id IS NULL OR p_actor IS NULL
          OR length(btrim(p_actor)) NOT BETWEEN 1 AND 128
          OR p_actor ~ '[[:cntrl:]]' OR p_reason IS NULL
          OR length(btrim(p_reason)) NOT BETWEEN 10 AND 1000
        THEN RAISE EXCEPTION 'invalid endpoint response request' USING ERRCODE='22023'; END IF;
        IF NOT EXISTS (
          SELECT 1 FROM public.tenant_memberships m
          WHERE m.tenant_id=p_tenant_id AND m.subject=p_actor AND m.status='active'
            AND m.role IN ('tenant_admin','security_manager')
        ) THEN RAISE EXCEPTION 'endpoint manager role required' USING ERRCODE='42501'; END IF;
        -- Serialize all response requests for this endpoint before checking
        -- pending actions, preventing concurrent duplicate isolation requests.
        PERFORM d.id FROM public.endpoint_devices d
        WHERE d.id=p_device_id AND d.tenant_id=p_tenant_id AND d.status='active'
        FOR UPDATE;
        IF NOT FOUND THEN
          RAISE EXCEPTION 'active endpoint not found' USING ERRCODE='P0002';
        END IF;
        UPDATE public.endpoint_response_actions a
        SET status='expired'
        WHERE a.tenant_id=p_tenant_id AND a.device_id=p_device_id
          AND a.status IN ('pending_approval','approved_for_dispatch')
          AND a.expires_at<=clock_timestamp();
        -- Do not create overlapping isolation requests for the same device.
        IF EXISTS (
          SELECT 1 FROM public.endpoint_response_actions a
          WHERE a.tenant_id=p_tenant_id AND a.device_id=p_device_id
            AND a.action='isolate'
            AND a.status IN ('pending_approval','approved_for_dispatch')
            AND a.expires_at>clock_timestamp()
        ) THEN RAISE EXCEPTION 'active isolation request already exists' USING ERRCODE='23505'; END IF;
        v_expiry := clock_timestamp() + interval '15 minutes';
        INSERT INTO public.endpoint_response_actions(
          tenant_id,device_id,action,reason,status,requested_by,expires_at
        ) VALUES (
          p_tenant_id,p_device_id,'isolate',btrim(p_reason),'pending_approval',p_actor,v_expiry
        ) RETURNING id INTO v_id;
        INSERT INTO public.audit_events(
          event_id,tenant_id,occurred_at,actor_subject,actor_type,action,
          resource_type,resource_id,outcome,authorization_reason,correlation_id
        ) VALUES (
          gen_random_uuid(),p_tenant_id,clock_timestamp(),p_actor,'user',
          'endpoint.response.request','endpoint_response_action',v_id::text,
          'succeeded','granted',gen_random_uuid()
        );
        RETURN QUERY SELECT v_id,'pending_approval'::text,v_expiry;
      END
      $function$
    """)

    op.execute("""
      CREATE FUNCTION public.aegis_endpoint_response_approve(
        p_tenant_id uuid,p_action_id uuid,p_actor text
      ) RETURNS TABLE(action_id uuid,status text,approved_at timestamptz)
      LANGUAGE plpgsql SECURITY DEFINER
      SET search_path=pg_catalog,public,pg_temp
      AS $function$
      DECLARE v_action public.endpoint_response_actions%ROWTYPE;
      DECLARE v_now timestamptz := clock_timestamp();
      BEGIN
        IF p_tenant_id IS NULL OR p_action_id IS NULL OR p_actor IS NULL
          OR length(btrim(p_actor)) NOT BETWEEN 1 AND 128
          OR p_actor ~ '[[:cntrl:]]'
        THEN RAISE EXCEPTION 'invalid endpoint response approval' USING ERRCODE='22023'; END IF;
        IF NOT EXISTS (
          SELECT 1 FROM public.tenant_memberships m
          WHERE m.tenant_id=p_tenant_id AND m.subject=p_actor AND m.status='active'
            AND m.role IN ('tenant_admin','security_manager')
        ) THEN RAISE EXCEPTION 'endpoint manager role required' USING ERRCODE='42501'; END IF;
        SELECT * INTO v_action FROM public.endpoint_response_actions a
        WHERE a.id=p_action_id AND a.tenant_id=p_tenant_id
        FOR UPDATE;
        IF NOT FOUND THEN RAISE EXCEPTION 'endpoint response request not found' USING ERRCODE='P0002'; END IF;
        IF v_action.requested_by=p_actor THEN
          RAISE EXCEPTION 'requester cannot approve own containment request' USING ERRCODE='42501';
        END IF;
        IF v_action.status<>'pending_approval' OR v_action.expires_at<=v_now THEN
          RAISE EXCEPTION 'endpoint response request is not approvable' USING ERRCODE='22023';
        END IF;
        UPDATE public.endpoint_response_actions
        SET status='approved_for_dispatch',approved_by=p_actor,approved_at=v_now
        WHERE id=p_action_id AND tenant_id=p_tenant_id;
        INSERT INTO public.audit_events(
          event_id,tenant_id,occurred_at,actor_subject,actor_type,action,
          resource_type,resource_id,outcome,authorization_reason,correlation_id
        ) VALUES (
          gen_random_uuid(),p_tenant_id,v_now,p_actor,'user',
          'endpoint.response.approve','endpoint_response_action',p_action_id::text,
          'succeeded','granted',gen_random_uuid()
        );
        RETURN QUERY SELECT p_action_id,'approved_for_dispatch'::text,v_now;
      END
      $function$
    """)

    op.execute("""
      CREATE FUNCTION public.aegis_endpoint_response_list(
        p_tenant_id uuid,p_actor text,p_limit integer
      ) RETURNS TABLE(
        action_id uuid,device_id uuid,action text,reason text,status text,
        requested_by text,requested_at timestamptz,expires_at timestamptz,
        approved_by text,approved_at timestamptz
      )
      LANGUAGE plpgsql SECURITY DEFINER
      SET search_path=pg_catalog,public,pg_temp
      AS $function$
      BEGIN
        IF p_tenant_id IS NULL OR p_actor IS NULL OR length(btrim(p_actor)) NOT BETWEEN 1 AND 128
          OR p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 200
        THEN RAISE EXCEPTION 'invalid endpoint response query' USING ERRCODE='22023'; END IF;
        IF NOT EXISTS (
          SELECT 1 FROM public.tenant_memberships m
          WHERE m.tenant_id=p_tenant_id AND m.subject=p_actor AND m.status='active'
            AND m.role IN ('tenant_admin','security_manager')
        ) THEN RAISE EXCEPTION 'endpoint manager role required' USING ERRCODE='42501'; END IF;
        RETURN QUERY SELECT a.id,a.device_id,a.action::text,a.reason::text,a.status::text,
          a.requested_by::text,a.requested_at,a.expires_at,a.approved_by::text,a.approved_at
        FROM public.endpoint_response_actions a
        WHERE a.tenant_id=p_tenant_id
        ORDER BY a.requested_at DESC,a.id
        LIMIT p_limit;
      END
      $function$
    """)

    for signature in (
      "aegis_endpoint_response_request(uuid,uuid,text,text)",
      "aegis_endpoint_response_approve(uuid,uuid,text)",
      "aegis_endpoint_response_list(uuid,text,integer)",
    ):
      op.execute(f"ALTER FUNCTION public.{signature} OWNER TO aegis_migrator")
      op.execute(f"REVOKE ALL ON FUNCTION public.{signature} FROM PUBLIC")
      op.execute(f"GRANT EXECUTE ON FUNCTION public.{signature} TO aegis_provisioner")


def downgrade() -> None:
    for signature in (
      "aegis_endpoint_response_list(uuid,text,integer)",
      "aegis_endpoint_response_approve(uuid,uuid,text)",
      "aegis_endpoint_response_request(uuid,uuid,text,text)",
    ):
      op.execute(f"DROP FUNCTION IF EXISTS public.{signature}")
    op.execute("DROP POLICY IF EXISTS audit_events_endpoint_response_migrator_append ON public.audit_events")
    op.execute("DROP TABLE IF EXISTS public.endpoint_response_actions")

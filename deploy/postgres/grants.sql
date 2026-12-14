-- Run as aegis_migrator after applying Alembic migrations.
-- Runtime is deliberately read-only for tenant/membership tables and append-only for audit.
GRANT SELECT ON ALL TABLES IN SCHEMA public TO aegis_runtime;
GRANT SELECT, INSERT ON TABLE audit_events TO aegis_runtime;

-- Provisioner receives no table privileges; it can execute only the audited function.
GRANT EXECUTE ON FUNCTION
    public.aegis_provision_tenant(text, text, text, text, text, uuid)
    TO aegis_provisioner;

-- Future tables default to SELECT only. Add write grants only with reviewed APIs/RLS.
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT SELECT ON TABLES TO aegis_runtime;

GRANT EXECUTE ON FUNCTION public.aegis_list_tenant_members(uuid, text) TO aegis_provisioner;
GRANT EXECUTE ON FUNCTION public.aegis_manage_tenant_member(uuid, text, text, text, text, text, uuid) TO aegis_provisioner;
GRANT EXECUTE ON FUNCTION public.aegis_accept_tenant_invitation(text, text, uuid) TO aegis_provisioner;

GRANT EXECUTE ON FUNCTION
    public.aegis_update_tenant_profile(uuid, text, text, uuid, text, text, text, integer, text)
    TO aegis_provisioner;

GRANT EXECUTE ON FUNCTION
    public.aegis_create_asset(uuid, text, text, uuid, text, text, text, text, text)
    TO aegis_provisioner;
GRANT EXECUTE ON FUNCTION
    public.aegis_update_asset(uuid, uuid, text, text, uuid, text, text, text, text, text, text)
    TO aegis_provisioner;


-- Public CVE catalogue: runtime read-only, dedicated ingestion writer only.
GRANT SELECT ON TABLE public.cve_catalog, public.nvd_feed_sync TO aegis_runtime;
GRANT SELECT, INSERT, UPDATE ON TABLE public.cve_catalog, public.nvd_feed_sync TO aegis_ingestor;


-- Tenant-scoped knowledge retrieval: runtime is read-only; ingestion is RLS-bound.
GRANT SELECT ON TABLE
    public.knowledge_embedding_spaces,
    public.knowledge_documents,
    public.knowledge_chunks
    TO aegis_runtime;

-- Embedding-space identity is immutable; a model/revision/dimension change
-- creates a new space rather than reinterpreting vectors already stored.
GRANT SELECT, INSERT ON TABLE public.knowledge_embedding_spaces TO aegis_ingestor;
GRANT SELECT, INSERT, UPDATE ON TABLE
    public.knowledge_documents,
    public.knowledge_chunks
    TO aegis_ingestor;

-- The ingestor can inspect only its own membership row through tenant_memberships RLS.
GRANT SELECT ON TABLE public.tenant_memberships TO aegis_ingestor;
GRANT USAGE ON TYPE public.vector TO aegis_runtime, aegis_ingestor;

-- Endpoint response approvals are exposed only through SECURITY DEFINER
-- functions to the provisioner. Keep the approval records unavailable to the
-- general read-only runtime role even though the baseline grant above covers
-- all ordinary tenant tables.
REVOKE ALL ON TABLE public.endpoint_response_actions FROM PUBLIC, aegis_runtime,
    aegis_provisioner, aegis_ingestor, aegis_webhook_worker;

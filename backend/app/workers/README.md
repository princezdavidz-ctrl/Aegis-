# Background workers

Workers process queued telemetry, scheduled scans, enrichment, report generation, and integration synchronization. Workers must authenticate as narrowly scoped service principals, enforce tenant isolation per message, be idempotent, bound retries, use dead-letter handling, and emit traceable audit records. Do not start active scans or response actions without a separately approved authorization scope.

## Endpoint webhook delivery

The dedicated webhook worker is documented in [WEBHOOK_DELIVERY.md](WEBHOOK_DELIVERY.md). It requires explicit process opt-in and a separate database-side global switch, both disabled by default. It uses the `aegis_webhook_worker` database identity, KMS envelope decryption, pinned-IP HTTPS delivery and lease-checked completion. Its per-tenant concurrency bound is local to one process and is not a production quota across replicas.

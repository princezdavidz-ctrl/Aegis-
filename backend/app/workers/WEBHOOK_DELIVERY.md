# Webhook delivery worker

## Security and activation gates

The webhook delivery process is deliberately fail-closed. It requires BOTH:

1. Process opt-in: `AEGIS_WEBHOOK_WORKER_ENABLED=true`.
2. Database opt-in: a database administrator explicitly enables the singleton
   row in `public.endpoint_webhook_delivery_control`. It is inserted with
   `enabled=false` by migration 0016.

Neither switch is changed by application startup or by this worker. Keep the
database switch OFF until the deployment, KMS policy, receiver idempotency and
operational monitoring have been reviewed. The process opt-in is an additional
deployment kill switch; setting it false and restarting/stopping the process
prevents new claims.

## Runtime configuration

Run from the backend package root:

```sh
python -m app.workers.webhook_delivery
```

Required environment:
- `AEGIS_WEBHOOK_WORKER_ENABLED=true` — explicit process opt-in.
- `AEGIS_WEBHOOK_WORKER_DATABASE_URL` — PostgreSQL asyncpg URL authenticated
  as the dedicated `aegis_webhook_worker` login, never the API runtime or
  provisioner account.
- AWS SDK credential chain with permission to call `kms:Decrypt` for the
  destination KMS keys. No static AWS credentials are read by the worker.

Optional bounded settings:
- `AWS_REGION` / `AWS_DEFAULT_REGION`
- `AEGIS_WEBHOOK_WORKER_BATCH_SIZE` (1–50, default 10)
- `AEGIS_WEBHOOK_WORKER_POLL_SECONDS` (0.25–60, default 2)
- `AEGIS_WEBHOOK_WORKER_CONCURRENCY` (1–10, default 5)
- `AEGIS_WEBHOOK_WORKER_TENANT_CONCURRENCY` (1–5, default 2)

The per-tenant semaphore is a per-process fairness/concurrency bound, not a
cross-replica tenant quota. Enforceable per-tenant rate/volume quotas and a
centralized operator kill switch still require a database control-plane
extension before multi-replica production activation.

## Processing flow

1. The worker claims a bounded batch through
   `aegis_webhook_worker_claim`; the claim transaction is committed before
   network activity begins.
2. KMS decrypts each envelope with tenant ID, destination ID and secret version
   as the encryption context. The plaintext signing secret is never logged or
   persisted by the worker.
3. The payload is serialized deterministically and delivered by
   `deliver_webhook_once`, which re-resolves DNS, rejects any non-global DNS
   answer, pins the TCP socket to one public IP, verifies TLS against the
   original hostname, refuses redirects, and bounds request/response sizes.
4. The stable outbox UUID is sent as the receiver idempotency key. Receivers
   should deduplicate on this key because a process can crash after the remote
   endpoint accepts a request but before the database completion transaction.
5. Only a bounded outcome, HTTP status, error code and duration are submitted
   to `aegis_webhook_worker_finish`. The lease token prevents stale workers
   from overwriting newer delivery attempts.

A transient KMS/preparation/network failure is retried through the database
state machine and eventually dead-lettered at the configured attempt ceiling.
The worker never stores response bodies, exception text, signing secrets or
request headers in delivery records or logs.

## Deliberate limitations

- This process is opt-in and the database switch remains OFF by default.
- The worker uses bounded per-process concurrency; it is not a cross-replica
  tenant quota or rate limiter.
- No automatic production activation, secret rotation, durable enqueue
  producer, delivery UI, or receiver-side idempotency implementation is
  included here.
- Do not enable the database switch until the production worker identity,
  KMS key policies, egress controls, monitoring, quotas, kill switch and
  end-to-end failure/replay tests are approved.

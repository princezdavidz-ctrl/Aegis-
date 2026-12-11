# Webhook delivery worker

`app.endpoint.webhook_worker.WebhookDeliveryWorker` implements a bounded,
one-batch delivery cycle. It must run with the dedicated
`aegis_webhook_worker` database login and a KMS provider configured with the
same key reference used by destination creation.

## Runtime contract

- The worker calls only `aegis_webhook_worker_claim` and
  `aegis_webhook_worker_finish`; it has no direct outbox/table access.
- The database global delivery switch remains OFF by default. A disabled
  claim returns no jobs, so the worker cannot deliver anything.
- Each claim is lease-token protected. Completion uses the exact outbox ID
  and lease token; stale or expired work is reported as `lease_lost`.
- Secret decryption binds tenant, destination and secret version. A key
  reference mismatch fails closed. Secret material is passed only to the
  transport and is never logged or persisted by this module.
- Delivery uses the pinned-IP HTTPS transport in a worker thread. The
  transport disables redirects, enforces HTTPS/DNS safety, and bounds I/O.
- Database state transitions own retry backoff and maximum-attempt handling.
  This worker does not implement its own retry loop.
- Concurrency is capped at four and each batch at ten jobs.

## Deployment and safety

This module is not a service manager, scheduler, or production enablement
switch. Deployment must separately provision the dedicated database role,
KMS permissions scoped to the configured key, process health monitoring and
an operator-controlled emergency stop. Never run this process with a runtime,
migrator, or admin DB credential.

## Delivery safeguards (migration 0017)

- The global `endpoint_webhook_delivery_control.enabled` flag remains false
  after migration. A database operator can stop new sends immediately by
  setting it to false; do not expose this global control to tenant-facing APIs.
- The worker calls `aegis_webhook_worker_authorize_delivery` immediately
  before secret decryption and network I/O. A global or tenant pause prevents
  the socket operation even if a job was already claimed.
- Tenant limits are stored in
  `endpoint_webhook_tenant_delivery_limits`. A missing row uses conservative
  defaults: enabled, 60 authorized attempts per minute and 10 in-flight
  sends. Set `enabled=false` for a tenant emergency stop. Rate and in-flight
  reservations are serialized per tenant and recorded as append-only
  `authorized` attempt events.
- Example operator emergency stop (execute only through the approved DBA
  access path):

  ```sql
  UPDATE public.endpoint_webhook_delivery_control
     SET enabled = false, updated_at = now(), updated_by = 'incident-operator'
   WHERE singleton = true;
  ```

- A tenant pause can be applied by inserting/updating that tenant's limits
  row with `enabled = false`. Tenant IDs and quota values must be validated
  through the normal administrative change process.
- Re-enabling global or tenant delivery is a deliberate operational action.
  Keep global delivery OFF until controls, credentials, monitoring and
  end-to-end staging tests have been reviewed. These controls do not replace
  per-destination disablement or incident response procedures.

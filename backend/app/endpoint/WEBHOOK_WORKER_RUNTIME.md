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
KMS permissions scoped to the configured key, process health monitoring,
tenant quotas, and an operator-controlled emergency stop. Keep the database
delivery switch OFF until those controls and an end-to-end staging test have
been reviewed. Never run this process with a runtime, migrator, or admin DB
credential.

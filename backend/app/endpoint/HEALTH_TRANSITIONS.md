# Endpoint health transition evaluator

The health evaluator is a bounded database-only worker. It does not send HTTP
requests and does not enable webhook delivery.

## State machine

- online -> stale when the last accepted heartbeat is older than the online
  threshold (default 120 seconds).
- stale -> offline when it is older than the stale threshold (default 900
  seconds).
- Any subsequently accepted heartbeat serializes on the endpoint device row
  and resets persisted health to online.
- Each state transition is emitted once. Repeated evaluator cycles see the
  persisted state and do not enqueue duplicates. A stale-to-offline transition
  has a distinct event identity and idempotency key.

## Concurrency and tenancy

The evaluator locks device rows with FOR UPDATE SKIP LOCKED, bounded by a
maximum batch of 100. Heartbeat acceptance uses the same device row lock and
updates last_heartbeat_at and last_heartbeat_event_id in that transaction.
This makes the database heartbeat timestamp authoritative; the scheduler never
trusts client-provided tenant IDs or observed timestamps for health state.
Transition state and outbox insertion commit together. A rollback restores
both. The enqueue function selects only active destinations in the device's
tenant that subscribe to the exact event type.

## Runtime

Call evaluate_endpoint_health_batch using the narrowly privileged
aegis_provisioner database identity. Run it periodically from an external
scheduler with non-overlapping invocations preferred; row locking and
SKIP LOCKED remain safe if invocations overlap. Each invocation processes
one batch only. Monitor evaluated and enqueued counts and scheduler errors.

Thresholds and batch size are validated and bounded. The evaluator performs no
outbound network I/O. The global webhook delivery switch remains OFF; staging
validation, credentials, operational monitoring and explicit operator
approval are required before any delivery is enabled.

# Webhook delivery worker database boundary

Migration 0016 adds a narrow database contract without enabling delivery.

- `aegis_webhook_worker` is a separate, non-superuser, NOINHERIT, NOBYPASSRLS
  login. It receives schema USAGE and EXECUTE on two functions only; it has no
  direct table privileges.
- `aegis_webhook_worker_claim(batch_size)` is disabled by default through the
  singleton delivery-control row. When enabled, it atomically claims due work
  using row locks with SKIP LOCKED, assigns a lease token and expiry, increments
  the bounded attempt count, appends a started event, and returns the encrypted
  secret envelope (never plaintext) with the event.
- `aegis_webhook_worker_finish(...)` requires the current unexpired lease token.
  It performs compare-and-set completion, bounded exponential retry, or
  dead-letter transition. Stale workers receive `lease_lost`.
- Attempt events are append-only. They record status, HTTP code, bounded error
  code and duration; never persist response bodies or request headers.
- The global switch remains OFF after migration. Only a database administrator
  should enable it after the worker's outbound HTTP implementation passes review.

## Pinned HTTPS transport primitive

`webhook_transport.deliver_webhook_once` implements one bounded HTTPS POST:

- Re-resolves the hostname immediately before delivery and rejects the entire
  DNS answer if any address is not globally routable.
- Connects the TCP socket directly to one selected resolved IP; TLS SNI and
  certificate hostname verification continue to use the original DNS name.
- Requires HTTPS on port 443, disables redirects, applies bounded connect/read
  timeouts, caps request and response bodies, and never returns response data.
- Signs the exact request body and timestamp with HMAC-SHA256 and includes a
  stable event UUID idempotency key.
- Classifies 2xx as delivered, transient HTTP/network failures as retry, and
  redirects/permanent 4xx responses as dead-letter. It does not persist or
  expose exception text, response bodies, headers, or secrets.

This is a transport primitive, not a running worker. It does not poll the
outbox, decrypt KMS envelopes, update delivery state, enforce per-tenant
quotas, or enable outbound delivery. The database global switch remains OFF.
A worker process, KMS integration, tenant quotas and operational kill switch
must be separately reviewed before production activation.

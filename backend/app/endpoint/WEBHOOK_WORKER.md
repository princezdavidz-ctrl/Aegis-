# Webhook delivery worker database boundary

Migration 0016 adds a narrow database contract without enabling delivery.

- aegis_webhook_worker is a separate, non-superuser, NOINHERIT, NOBYPASSRLS
  login. It receives schema USAGE and EXECUTE on two functions only; it has no
  direct table privileges.
- aegis_webhook_worker_claim(batch_size) is disabled by default through the
  singleton delivery-control row. When enabled, it atomically claims due work
  using row locks with SKIP LOCKED, assigns a lease token and expiry, increments
  the bounded attempt count, appends a started event, and returns the encrypted
  secret envelope (never plaintext) with the event.
- aegis_webhook_worker_finish(...) requires the current unexpired lease token.
  It performs compare-and-set completion, bounded exponential retry, or
  dead-letter transition. Stale workers receive lease_lost.
- Attempt events are append-only. They record status, HTTP code, bounded error
  code and duration; never persist response bodies or request headers.
- The global switch remains OFF after migration. Only a database administrator
  should enable it after the worker's outbound HTTP implementation passes review.

This is a database state-machine boundary, not a running worker. A production
worker must still perform delivery-time DNS resolution, reject every
non-global result, pin the actual socket connection to a resolved address
while preserving TLS SNI and hostname verification, disable redirects, cap
timeouts and response sizes, decrypt via KMS with the tenant/destination/
version encryption context, and apply tenant quotas and an operational kill
switch. No worker process or outbound HTTP delivery is enabled by this PR.

# Endpoint response approval workflow

This milestone implements a two-person approval record for endpoint isolation.
A tenant security manager or tenant administrator requests isolation with a
justification. A different active manager must approve within 15 minutes.
Requests are tenant-scoped, serialized under a row lock, and audited.

**Approval is not execution.** The current milestone deliberately does not
dispatch a command, modify host firewall state, or claim that a device has been
isolated. A later milestone must add an authenticated agent command channel,
short-lived signed commands, replay protection, endpoint-side execution
validation, health checks, release/recovery behavior, and independent staging
tests before approved requests can be dispatched.

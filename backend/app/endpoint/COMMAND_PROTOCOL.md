# Signed endpoint command protocol (protocol foundation)

## Scope

This document and `commands.py` define the cryptographic wire contract only.
They do **not** create a dispatch endpoint, persist commands, execute host
changes, or make an approval record equivalent to a completed action.

## Claims

Every signed command contains:

- schema version;
- unique command ID and approval-action ID;
- tenant and device UUIDs;
- allowlisted action (`isolate` or `release`);
- issue and expiry timestamps;
- a high-entropy nonce;
- an operator reason.

The Ed25519 signature covers deterministic compact, sorted JSON. The signing
private key must remain in a server-side KMS/HSM-backed signer and must never be
distributed to agents. Agents receive only the pinned verification public key.

## Verification requirements

Before accepting a command, an agent must verify the signature, exact tenant
and device identity, issue-time clock skew, expiry, and the five-minute maximum
lifetime. The agent must then atomically persist the command ID and nonce in a
durable replay ledger before any state transition. Duplicate IDs/nonces,
unknown schema versions, malformed signatures, and storage errors fail closed.

## Dispatch prerequisites (not implemented by this protocol foundation)

1. A transactional server outbox that only emits commands for approved,
   unexpired response actions and active enrolled devices.
2. A tenant/device-authenticated agent poll endpoint; no arbitrary device ID
   supplied by an unauthenticated caller.
3. KMS/HSM signing with key ID/version rotation and public-key pinning.
4. Atomic replay ledger and command result idempotency on each agent.
5. Strictly allowlisted isolation and release adapters for each supported OS.
6. A documented recovery path that prevents permanent lockout when the control
   plane is unavailable, including bounded isolation leases and local safety.
7. Signed acknowledgements/results, audit correlation, and bounded retries.
8. Staging-only end-to-end validation before any production enablement.

No endpoint network controls are changed by this milestone. The command
protocol remains inert until all dispatch and agent-execution prerequisites
are implemented and independently tested.

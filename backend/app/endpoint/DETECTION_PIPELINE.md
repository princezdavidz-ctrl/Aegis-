# Endpoint process detection pipeline

AEGIS evaluates signed process-inventory events from enrolled endpoints. The
current first rule identifies a narrow set of credential-access utilities by
executable basename. The rule emits a medium-severity indicator, not a claim
that a host is compromised. Presence may be authorized testing or administration.

## Privacy and evidence

- Uses process executable names and bounded PIDs only.
- Does not collect or store command lines, process memory, credentials, or file contents.
- The collector already omits command-line arguments on Windows, Linux and macOS.
- Rule evidence records only matched names and bounded PID lists.
- Client-supplied tenant identity is never accepted; tenant/device ownership is
  resolved from the persisted signed event.

## Processing guarantees

The detection worker claims a bounded batch of process events using
FOR UPDATE SKIP LOCKED. It evaluates rules locally and persists findings plus
the processed-event marker in the same transaction. A rollback makes events
eligible for retry. Unique tenant/source-event/rule constraints and the marker
prevent duplicate findings. There is no outbound network activity.

## Analyst workflow

Authorized tenant administrators and security managers can list findings and
filter by status, then acknowledge or resolve them. Findings remain tenant
scoped and carry source event identity for traceability.

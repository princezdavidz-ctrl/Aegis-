# Webhook destination management

Migration 0014 provides tenant-manager SECURITY DEFINER operations; migration
0015 binds the destination UUID before envelope encryption. The FastAPI API
exposes tenant-scoped create, list and disable operations at
`/api/v1/webhooks`.

## API and secret handling

- Creation requires a verified tenant context and tenant-admin/security-manager
  role. The tenant ID is never accepted from the request body.
- The API validates the HTTPS destination and event-type allowlist, generates
  a 256-bit random signing secret, encrypts it with the configured AWS KMS
  envelope provider, and persists only ciphertext and the KMS key reference.
- KMS encryption context binds the envelope to the exact tenant, destination
  UUID and secret version. The plaintext signing secret is returned once in
  the create response; it is never returned by list or disable operations.
- Configure `AEGIS_WEBHOOK_KMS_KEY_ID` and the ECS task role. The role needs
  only the required KMS GenerateDataKey and Decrypt permissions for that key.
  boto3 uses the AWS SDK credential chain; do not configure static credentials.
- If the KMS key is not configured, creation fails closed. Listing and
  disabling still require the provisioner database and manager authorization.
- Disable is tenant- and destination-scoped. A disabled destination cannot be
  re-enabled through this API.

## Explicitly not implemented

Secret rotation, immutable API audit events, durable enqueue integration,
outbox worker leasing, pinned-IP HTTP delivery, retry scheduling, delivery
attempt records, tenant quotas and the global delivery kill switch remain
separate work. No outbound HTTP delivery is enabled by this API. The API
creation endpoint must not be interpreted as proof that notifications are
being delivered.

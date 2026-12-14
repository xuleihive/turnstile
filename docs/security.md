# Security

## Secrets

Never commit `.env`, Azure parameter files with values, publish profiles, certificates, keys, tokens, connection strings, database dumps, or deployment packages. Use Key Vault and managed identity for Azure-hosted workloads.

Provider credentials are write-only through the API, encrypted before persistence, redacted from reads, and excluded from logs. APIM subscription-key reveal responses are Owner-only and use `Cache-Control: no-store`.

Bootstrap 6 personal plugins keep OAuth credentials in macOS Keychain and return only
local references to Magpie's account store. Gateway JWTs remain in memory and last at
most 15 minutes. Image workers receive a separate image-only capability. Unsupported
hosts or locked/unavailable secure storage produce an explicit error, not a plaintext
fallback. Native Keychain access can require a user permission prompt.

JWT-only removes a long-lived client subscription key; bearer JWTs and refresh tokens
still require protection. Keychain is not a guarantee against malware controlling the
user session. Signed JWT payloads are readable; do not add unnecessary personal data or
forward full tokens to model suppliers. Reuse employee IDs for accounting. An optional
employee contact email is directory metadata, not proof of email ownership or authority.

## Identity and authorization

- Microsoft Entra tokens are signature-, audience-, issuer-, and domain-validated.
- Application sessions are HTTP-only and secure in production.
- Governance mutations are Owner-only.
- Managed identities receive narrowly scoped data-plane and management-plane roles.
- APIM removes Turnstile-internal headers before forwarding requests to providers.

## Telemetry privacy

Usage events contain identifiers, status, latency, token counts, and pricing metadata. Prompt and completion content must not be emitted to Event Hubs, logs, metrics, or PostgreSQL.

## Pre-push review

1. Run a secret scanner over tracked files.
2. Review `git diff --cached`.
3. Confirm ignored local configuration is not staged.
4. Confirm generated packages and logs are absent.
5. Rotate any value that may have been exposed before relying on history cleanup.

# 04 Safety and Governance

## Security baseline

- Use least-privilege service accounts.
- Isolate automation in a dedicated Windows profile or VM.
- Require MFA for sensitive systems.
- Store secrets in a vault, never plaintext in repo.

## Policy guardrails

- Deny actions involving payments, legal submission, or account deletion without two-step approval.
- Deny execution on unknown domains by default.
- Deny direct shell commands outside an allowlisted command set.

## Logging requirements

Each action record must include:

- Timestamp
- Actor identity
- Requested action
- Tool used
- Result code
- Evidence link or artifact path

## Incident protocol

1. Stop all active jobs.
2. Revoke active tokens.
3. Export logs and evidence snapshot.
4. Perform root-cause analysis.
5. Add prevention rule before restart.

## Compliance notes

- Follow platform terms of service.
- Avoid bypassing required training, exams, or attestation systems.
- Keep human accountability for final submissions.

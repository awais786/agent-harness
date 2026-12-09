# Security policy

Agent Harness enforces policy and approvals around AI agent actions, so security reports are a priority.

## Reporting a vulnerability

Please **do not open a public issue**. Report privately through GitHub:
**Security → Report a vulnerability** on this repository.

Include what you found, how to reproduce it, and the impact you expect. We aim to acknowledge reports within 5 working days.

## Scope

In scope: anything that lets an action bypass the Action Gateway, policy or approval checks; approval forgery or reuse; secret values leaking into events, logs or API responses; duplicate execution despite idempotency.

Known limits of v0.1 (an agent running as an approver's OS user, or with read or write access to the harness config or data directory) are documented in [ADR-06](docs/decisions/ADR-06-principals-approval-authentication.md) and are not vulnerabilities by themselves.

## Supported versions

Pre-release: only the latest `main` is supported.

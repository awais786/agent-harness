# ADR-06: Principals and the approval authentication path

**Status:** Accepted
**Date:** 2026-12-09

**Threat.** An agent with shell access in the same environment could run `agent-harness approvals approve`, call the API, or edit the database.

**Decision.**
- Principal = `{principal_id, kind: human|agent|system, channel: cli|api}`. The run's agent principal can never decide an approval.
- **CLI (v0.1): Ed25519-signed decisions.**
  - Each approver has an Ed25519 key pair, created with `agent-harness keys init`. The private key is stored outside the harness data directory: in the OS keychain, or in a file readable only by the operator's OS user.
  - The harness holds only approvers' **public keys**, registered in the project config (`approvers: [{principal_id, public_key}]`). Verifying a signature needs only the public key, so nothing in the agent's environment can create one.
  - A decision is signed over the canonical bytes of `{approval_id, binding_hash, decision, principal_id, decided_at}`. The binding hash is the one defined in ADR-05, so a signature can't be moved to another approval or to changed arguments.
  - The gateway verifies the signature before applying a decision. A missing or invalid signature leaves the approval pending and records a `command.received` event with the rejection reason.
  - Library: `cryptography` (a plain crypto library, allowed in core).
- **Why not HMAC.** A shared secret must be present wherever signatures are checked, which is the agent application's process. An agent with shell access there could read it and sign its own approval.
- **API (v0.3):** authenticated sessions with roles viewer, approver and operator.
- **Documented v0.1 limits:**
  - If the agent can read an approver's private key, approvals can't be guaranteed.
  - If the agent can write the project config, it could register its own public key. The config file must not be writable by the agent's OS user.
  - Container or OS user separation remains the real boundary; signing makes a direct database edit detectable, not impossible.

**Tests.**
- The agent principal tries to approve through the CLI without a private key: rejected.
- A decision signed by a key not in `approvers`: rejected.
- A valid signature replayed on another approval, or after the arguments changed: rejected.
- A direct database update that marks an approval approved without a valid signature: detected by the gateway and not applied.
- Through the API without a session (v0.3): rejected.

# ADR-06: Principals and the approval authentication path

**Status:** Accepted, amended 2026-12-10 (signed decisions removed), amended 2026-12-12 (the OS account, not the environment)
**Date:** 2026-12-09

**Threat.** An agent with shell access in the same environment could run `agent-harness approvals approve`, call the API, or edit the database.

**Decision (as amended).**
- Principal = `{principal_id, kind: human|agent|system, channel: cli|api}`. The run's agent principal can never decide an approval.
- **CLI (v0.1): named approvers, no signatures.**
  - The project config lists who may approve: `approvers: [alice, bob]`.
  - `agent-harness approvals approve <id>` decides as the OS user running it (no override). The OS user is the process's account as the operating system reports it (`pwd.getpwuid(os.getuid())` on POSIX), never `USER` or `LOGNAME`, which whoever starts the process can set (#119). A user id with no account name is refused. Windows has no `pwd`, so there it is `getpass.getuser()`. It writes a command record (ADR-01); the agent's own process applies it, so the agent's `approvers` list is the only one that counts and two lists can never disagree.
  - A decision is still bound to the exact request: the binding hash (ADR-05) is recomputed from the stored records when the approval is applied and again before execution, so changed arguments are refused.
  - Decisions are single-use (compare-and-set), audited as command records (ADR-01), and expire.
- **API (v0.3):** authenticated sessions with roles viewer, approver and operator.
- **v0.1 limits, stated plainly:**
  - The real boundary is OS user or container separation. An agent that runs as the approver's OS user, or can write the database or the config, can approve its own requests.
  - Run the agent as a different OS user (or in a container) from the approvers, and keep the config and database out of its reach, read and write: the database holds plain sensitive arguments (ADR-05). Make the database file readable only by the approvers' account.

**Why the 2026-12-12 amendment.** `getpass.getuser()` reads `LOGNAME`, `USER`, `LNAME` and `USERNAME` before the account, so `USER=alice agent-harness approvals approve ID` let any local process act as alice. It matters more since `actions resolve` (ADR-08) is applied at once by the CLI process: a resolve lifts a hold. Reading the account fixes the spoof, but it is still not a strong identity: an agent running as the approver's account *is* that account (see the v0.1 limits above).

**Why the 2026-12-10 amendment.** The original decision added Ed25519-signed decisions so that a direct database edit would be detectable. In practice it made setup much heavier (key pairs, key files, public keys in config, a crypto dependency) while the original ADR already stated that OS separation remains the real boundary. For a single-team v0.1 the cost outweighed the benefit. Signing can return with the API (v0.3) if multi-user deployments need it.

**Tests.**
- The agent principal tries to approve: rejected.
- A principal not in `approvers` tries to approve: rejected.
- `USER` / `LOGNAME` set to an approver's name: ignored; the principal is the real account.
- A user id with no account name: refused.
- An approval is decided once; a second decision (CLI and API racing) is rejected.
- Arguments changed after the approval was requested: refused, before applying and before executing.
- Through the API without a session (v0.3): rejected.

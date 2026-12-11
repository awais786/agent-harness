# ADR-01: Process model and command records

**Status:** Accepted, amended 2026-12-10 (who applies decisions; no reconcile command in v0.1) and 2026-12-11 (resolve, #117)
**Date:** 2026-12-09

**Context.** The agent application, the CLI and the Management API are separate processes. The CLI and API must be able to approve, reject and cancel (and, from v0.3, request reconciliation) without reaching into the agent's process.

**Decision.**
- All three processes share one SQLite database.
- The CLI and API never call the agent process. They write **command records**: `{command_id, type: approve|reject|cancel, target_id, principal, created_at, status: pending|applied|rejected}`. A `reconcile` type returns with the Management API (v0.3).
- The gateway reads pending commands for its run at every gateway boundary (before policy evaluation, while waiting for approval, after execution), and applies them in one transaction with their events (`command.received`, `command.applied`).
- **Cancel** and **resolve** (a person's answer to an unknown outcome, ADR-08) are applied at once by the process that writes them: the agent's process may be long gone, and resolve checks the approver list of the harness that writes it (from `harness.yaml`). **Approve/reject** are applied by the agent's own process, through the same checks and compare-and-set on the approval row (ADR-06), so the agent's approver list is the only one that counts. The CLI waits briefly for the outcome. The agent's process applies a decision only while a call is waiting on that approval: if the agent isn't running, the command stays pending until it is. After a crash, `harness.recover()` at startup expires approvals the stopped call was waiting for, fails their run, and refuses decisions sent for them, so nothing hangs or runs late.

**Consequences.** Cancellation is cooperative: it stops the next governed action, not the agent mid-step. Reconciliation runs in the agent application, which owns the reconciliation code (at startup: `harness.recover()`, then `harness.reconcile_all()`).

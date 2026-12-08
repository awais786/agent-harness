# ADR-01: Process model and command records

**Status:** Accepted
**Date:** 2026-12-09

**Context.** The agent application, the CLI and the Management API are separate processes. The API must be able to approve, cancel and request reconciliation without reaching into the agent's process.

**Decision.**
- All three processes share one SQLite database.
- The CLI and API never call the agent process. They write **command records**: `{command_id, type: approve|reject|cancel|reconcile, target_id, principal, created_at, status: pending|applied|rejected}`.
- The gateway reads pending commands for its run at every gateway boundary (before policy evaluation, while waiting for approval, after execution), and applies them in one transaction with their events (`command.received`, `command.applied`).
- Approve/reject also update the approval row by compare-and-set (ADR-06), so a decision takes effect even if the agent process is down.

**Consequences.** Cancellation is cooperative: it stops the next governed action, not the agent mid-step. Reconciliation runs in the agent application, which owns the reconciliation code.

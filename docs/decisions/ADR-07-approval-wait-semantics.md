# ADR-07: Approval wait semantics

**Status:** Accepted, amended 2026-12-10 (connector list matches what is built)
**Date:** 2026-12-09

**Decision.** v0.1 ships one mode, **block**:

- The gateway call waits, polling for the decision (and for command records, ADR-01), until approval, rejection or expiry (`approval_timeout_seconds`, default 300).
- On approval the action executes and the agent receives its result.
- On rejection or expiry the agent receives a structured tool result: `{"status": "rejected"|"expired", "reason": ...}`. Nothing executes.
- All connectors use block: the tool-schema dispatcher today; the MCP server and Claude Agent SDK connector when they are built.
- MCP clients have their own tool-call timeouts. The connector docs must state that the client timeout has to exceed `approval_timeout_seconds`, or the client gives up while the approval is still pending.

**Deferred: `defer` mode.** Returning `{"status": "pending_approval", "approval_id": ...}` immediately and executing on a later call with the same idempotency key is postponed until a run-resume (runner) design exists. The `pending_approval` result shape is reserved for it.

**Why.** Blocking is simplest for short approvals and needs no runner. Deferring is needed for long approvals but depends on the application being able to resume a run, which is out of scope for v0.1.

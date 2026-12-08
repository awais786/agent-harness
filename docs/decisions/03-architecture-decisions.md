# Agent Harness — Proposed Architecture Decisions (ADR-01 to ADR-08)

**Status of each ADR:** Proposed. Confirm or change before milestone M1 starts; once accepted, split each into `docs/decisions/ADR-0N-<slug>.md`.

---

## ADR-01 Process model and command records

**Context.** The agent application, the CLI and the Management API are separate processes. The API must be able to approve, cancel and request reconciliation without reaching into the agent's process.

**Decision.**
- All three processes share one SQLite database.
- The CLI and API never call the agent process. They write **command records**: `{command_id, type: approve|reject|cancel|reconcile, target_id, principal, created_at, status: pending|applied|rejected}`.
- The gateway reads pending commands for its run at every gateway boundary (before policy evaluation, while waiting for approval, after execution), and applies them in one transaction with their events (`command.received`, `command.applied`).
- Approve/reject also update the approval row by compare-and-set (ADR-06), so a decision takes effect even if the agent process is down.

**Consequences.** Cancellation is cooperative: it stops the next governed action, not the agent mid-step. Reconciliation runs in the agent application, which owns the reconciliation code.

## ADR-02 SQLite with multiple writer processes

**Decision.**
- WAL journal mode, `busy_timeout` of 5 s, `synchronous=NORMAL` (FULL for the write-ahead `EXECUTING` commit).
- Short transactions; no transaction held across an `await` on external I/O.
- Migrations: Alembic over SQLAlchemy Core (or a small in-house runner; decide in H-03).
- Storage interface defined so a PostgreSQL backend can be added. Move to PostgreSQL when several hosts need the same data or write contention shows up in tests.

**Test plan.** Three processes (agent, CLI, API) writing concurrently for 60 s: no lost writes, no `database is locked` errors.

## ADR-03 Event schema v1

**Decision.** Every event has:

```json
{
  "event_id": "uuid",
  "seq": 42,
  "schema_version": 1,
  "type": "action.approved",
  "timestamp": "2026-12-09T00:00:00Z",
  "run_id": "uuid",
  "agent_id": "demo-agent",
  "action_execution_id": "uuid",
  "correlation_id": "uuid",
  "actor": {"kind": "human", "id": "awais", "channel": "cli"},
  "payload": {}
}
```

- `seq` is monotonic per run, assigned in the same transaction as the event. It is used for SSE `Last-Event-ID` resume.
- Payloads never contain secret values (ADR-05).
- The full event type list is in the harness spec, FR-11. Every management command has its own event type.
- Schema changes: new optional fields → same version; anything else → `schema_version + 1`, with the API serving both for one release.

## ADR-04 State machines and display status

**Decision.** Run and action states as listed in the harness spec (FR-02, FR-03). `DENIED` (policy), `REJECTED` (human) and `EXPIRED` (no decision in time) are separate states.

Display status, computed in the backend:

| Display status | Rule |
|---|---|
| Blocked | DENIED, REJECTED, EXPIRED |
| Waiting | PENDING, WAITING_APPROVAL, AUTHORIZED, EXECUTING |
| Failed | FAILED, or verification failed |
| Unknown | OUTCOME_UNKNOWN, REQUIRES_RECONCILIATION |
| Executed | SUCCEEDED, no verifier or verification pending |
| Verified | SUCCEEDED and verification passed |
| Cancelled | CANCELLED |

The agent's `claimed_result` is shown next to these statuses as a claim. It never changes them.

Every allowed transition maps to exactly one event type. Invalid transitions raise and are covered by tests.

## ADR-05 Sensitive arguments and redaction

**Context.** Events and logs must not contain secrets, but approvers must see the exact arguments they approve.

**Decision.**
- Action schemas mark sensitive fields (`Secret[str]` or field metadata).
- Plain validated arguments are stored once, in a `sensitive_arguments` table keyed by action execution ID.
- Events, logs, CLI listings and normal API responses hold only redacted copies.
- Plain arguments are returned only to principals with the approver role, on the approval inspect endpoint and command.
- The approval binding hash is calculated from the plain canonical arguments, so redaction never weakens the binding.
- Retention: plain arguments can be purged after a configured period; the hash and redacted copy remain.

## ADR-06 Principals and the approval authentication path

**Threat.** An agent with shell access in the same environment could run `agent-harness approvals approve`, call the API, or edit the database.

**Decision.**
- Principal = `{principal_id, kind: human|agent|system, channel: cli|api}`. The run's agent principal can never decide an approval.
- **CLI (v0.1):** approval decisions require an approver key held outside the harness data directory (for example in the OS keychain or an environment variable that only the operator's shell has). Decisions are signed with it.
- **API (v0.3):** authenticated sessions with roles viewer, approver and operator.
- **Documented v0.1 limit:** if the agent can read the approver key or write the database directly, approvals can't be guaranteed. Run agents without access to the harness data directory and approver credentials. Container or OS user separation is the real boundary.

**Tests.** The agent principal tries to approve through the CLI without the key, through the API without a session, and by a direct database update with signature checking enabled. All must fail or be detected.

## ADR-07 Approval wait semantics

**Decision.** Configurable per action, defaulting to **block**:

- **block (default):** the gateway call waits, polling for the decision, until approval, rejection or expiry (`approval_timeout_seconds`, default 300). The agent receives the action result, or a structured `{"status": "rejected"|"expired", "reason": ...}` tool result.
- **defer:** the gateway returns `{"status": "pending_approval", "approval_id": ...}` immediately. The application can resume the run later; the approved action is executed on the next call that has the same idempotency key.

Connector behaviour: the MCP server and dispatcher support both; the Claude Agent SDK connector uses block.

**Why.** Blocking is simplest for short approvals and needs no runner. Deferring is needed for long approvals but depends on the application being able to resume a run.

## ADR-08 Idempotency key ownership and the write-ahead rule

**Decision.**
- Keys are supplied by application code, or derived by the gateway as `hash(run_id, action_name, step_seq)`, where `step_seq` is the per-run count of governed calls to that action. The agent never supplies or influences a key.
- Two deliberate identical orders in one run get different keys (different `step_seq`). A retried tool call carries the same key only if the connector marks it as a retry.
- **Write-ahead:** before any external call, the gateway commits `EXECUTING` with the key and request. Only then does it call out.

Duplicates by existing state:

| Existing state | Result |
|---|---|
| SUCCEEDED | Return the stored result |
| FAILED (definite) | Retry only if the action's retry policy allows |
| EXECUTING found after restart | Mark REQUIRES_RECONCILIATION |
| OUTCOME_UNKNOWN | Refuse until reconciled |

- When the external API supports it (for example a broker client order ID), the key is passed through.

**Crash cases.**
- Crash before the `EXECUTING` commit: nothing was sent, so it is safe to retry.
- Crash after the commit but before or during the call: on restart the action becomes REQUIRES_RECONCILIATION and is never resent blindly.

# ADR-04: State machines and display status

**Status:** Accepted
**Date:** 2026-12-09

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

### Run transitions (added 2026-12-09, H-05)

Each cell is the event recorded for that change. Pairs not listed are invalid.

| From | Allowed targets and events |
|---|---|
| CREATED | RUNNING `run.started` · FAILED `run.failed` · CANCELLED `run.cancelled` |
| RUNNING | COMPLETED `run.completed` · FAILED `run.failed` · CANCELLED `run.cancelled` · TIMED_OUT `run.timed_out` · WAITING_APPROVAL `run.waiting_approval` · RECOVERY_REQUIRED `run.recovery_required` |
| WAITING_APPROVAL | RUNNING `run.resumed` · REJECTED `run.rejected` · FAILED `run.failed` · CANCELLED `run.cancelled` · TIMED_OUT `run.timed_out` |
| RECOVERY_REQUIRED | RUNNING `run.resumed` · FAILED `run.failed` · CANCELLED `run.cancelled` |
| COMPLETED, FAILED, REJECTED, CANCELLED, TIMED_OUT | none (terminal) |

`run.waiting_approval`, `run.recovery_required`, `run.rejected` and `run.resumed` were added to the FR-11 event list for this table (new event types: no schema-version change under ADR-03). Action transitions are below.

### Action transitions (added 2026-12-09, H-08)

| From | Allowed targets and events |
|---|---|
| PENDING | AUTHORIZED `action.policy_evaluated` · DENIED `action.denied` · WAITING_APPROVAL `action.approval_requested` · CANCELLED `action.cancelled` |
| WAITING_APPROVAL | AUTHORIZED `action.approved` · REJECTED `action.rejected` · EXPIRED `approval.expired` · CANCELLED `action.cancelled` |
| AUTHORIZED | EXECUTING `action.started` · CANCELLED `action.cancelled` |
| EXECUTING | SUCCEEDED `action.completed` · FAILED `action.failed` · OUTCOME_UNKNOWN `action.outcome_unknown` · REQUIRES_RECONCILIATION `recovery.required` |
| OUTCOME_UNKNOWN | REQUIRES_RECONCILIATION `recovery.required` · SUCCEEDED `recovery.completed` · FAILED `recovery.completed` |
| REQUIRES_RECONCILIATION | SUCCEEDED `recovery.completed` · FAILED `recovery.completed` |
| DENIED, REJECTED, EXPIRED, CANCELLED, SUCCEEDED, FAILED | none (terminal) |

An uncertain action (EXECUTING, OUTCOME_UNKNOWN, REQUIRES_RECONCILIATION) can never return to AUTHORIZED or EXECUTING: it is settled only by reconciliation (FR-09). `action.cancelled` was added to FR-11 for this table.

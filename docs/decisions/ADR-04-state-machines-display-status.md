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
